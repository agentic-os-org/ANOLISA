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

    def test_relative_log_survives_upstream_build_install_and_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            source = root / "source tree/linux-6.12.9"
            source.mkdir(parents=True)
            (source / "Makefile").touch()
            (source.parent / "linux-6.12.9.tar.xz").write_bytes(b"cached")
            (root / "logs").mkdir()
            result = self._run_bash(
                f"""
                cd "{root}"
                WORK_DIR="source tree"
                LOG_FILE="logs/build log"
                source "{SCRIPT}"
                KERNEL_VERSION=6.12.9
                IMAGE_TARGET=bzImage
                SUDO_CMD=""
                wget() {{ return 90; }}
                make() {{ echo "phase $*"; }}
                update_grub_config() {{ :; }}
                ps() {{ :; }}
                (build_upstream) >/dev/null
                (install_kernel upstream 6.12.9) >/dev/null
                show_status
                """
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            log = (root / "logs/build log").read_text()
            self.assertIn("phase defconfig", log)
            self.assertIn("phase modules_install", log)
            self.assertIn("phase install", result.stdout)
            self.assertFalse((source / "logs").exists())

    def test_relative_srpm_topdir_and_log_use_invocation_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            top = root / "rpmbuild"
            (top / "SRPMS").mkdir(parents=True)
            (top / "SPECS").mkdir()
            (top / "SRPMS/kernel-6.6.102-5.2.alnx4.src.rpm").write_bytes(b"cached")
            result = self._run_bash(
                f"""
                cd "{root}"
                OUTPUT_DIR=rpmbuild
                LOG_FILE=build.log
                source "{SCRIPT}"
                KERNEL_VERSION=6.6.102-5.2.alnx4
                yumdownloader() {{ return 90; }}
                rpm() {{
                    case "$1" in
                        -qp) echo "kernel-6.6.102-5.2.alnx4:1" ;;
                        -qpl) echo kernel.spec ;;
                    esac
                }}
                rpmbuild() {{ echo "$*"; }}
                build_srpm
                """
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"_topdir {top}", result.stdout)
            self.assertIn("-bc kernel.spec", (root / "build.log").read_text())
            self.assertFalse((top / "SPECS/build.log").exists())

    def test_tilde_path_overrides_expand_to_home(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            (home / "build.log").write_text("tilde log line\n")
            result = self._run_bash(
                f"""
                cd "{root}"
                HOME="{home}"
                OUTPUT_DIR="~/rpmbuild"
                WORK_DIR="~"
                LOG_FILE="~/build.log"
                OS_RELEASE_FILE="~/os-release"
                BOOT_CONFIG_DIR="~/boot"
                KBUILD_OUTPUT="~/kbuild"
                KCONFIG_CONFIG="~/board.config"
                source "{SCRIPT}"
                printf '%s\n' "$OUTPUT_DIR" "$WORK_DIR" "$LOG_FILE" "$OS_RELEASE_FILE" "$BOOT_CONFIG_DIR" "$KBUILD_OUTPUT" "$KCONFIG_CONFIG"
                ps() {{ :; }}
                show_status
                """
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"{home}/rpmbuild", result.stdout)
            self.assertIn(f"\n{home}\n", result.stdout)
            self.assertIn(f"{home}/build.log", result.stdout)
            self.assertIn(f"{home}/os-release", result.stdout)
            self.assertIn(f"{home}/boot", result.stdout)
            self.assertIn(f"{home}/kbuild", result.stdout)
            self.assertIn(f"{home}/board.config", result.stdout)
            self.assertIn("tilde log line", result.stdout)
            self.assertFalse((root / "~").exists())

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
                rpm() {{
                    case "$1" in
                        -qp) echo "kernel-6.6.102-5.2.alnx4:1" ;;
                        -qpl) echo kernel.spec ;;
                    esac
                }}
                rpmbuild() {{
                    if [ "$1" = -bc ]; then
                        printf '%s\\n' "$@" > "{tmp}/compile-args"
                    fi
                }}
                build_srpm
                """
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("Building kernel: 6.6.102-5.2.alnx4.x86_64", res.stdout)
            self.assertNotIn("Building kernel: latest", res.stdout)
            args = (tmp / "compile-args").read_text().splitlines()
            defines = [value for key, value in zip(args, args[1:]) if key == "--define"]
            self.assertIn("_smp_build_ncpus 2", defines)
            self.assertIn("_smp_mflags -j2", defines)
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
                rpm() {{
                    case "$1" in
                        -qp) echo "kernel-6.6.99-1.alnx4:1" ;;
                        -qpl) echo kernel.spec ;;
                    esac
                }}
                rpmbuild() {{ return 0; }}
                build_srpm
                """
            )
            self.assertEqual(res_explicit.returncode, 0, msg=res_explicit.stdout + res_explicit.stderr)
            self.assertIn("Building kernel: 6.6.99-1.alnx4.x86_64", res_explicit.stdout)
            self.assertFalse(yd_marker.exists())

    def _select_srpm(self, root, *, cached=True, header="kernel-6.6.102-5.2.alnx4:1",
                     spec="kernel.spec", corrupt=False):
        out = root / "rpmbuild"
        cache = out / "SRPMS"
        cache.mkdir(parents=True)
        (out / "SPECS").mkdir()
        (root / "custom-specs").mkdir()
        (out / "SPECS/kernel.spec").write_text("stale spec", encoding="utf-8")
        # Carry each source release through extraction to the spec read by rpmbuild.
        other = cache / "kernel-6.6.200-7.alnx4.src.rpm"
        other.write_text("6.6.200-7.alnx4", encoding="utf-8")
        wanted = cache / "kernel-6.6.102-5.2.alnx4.src.rpm"
        if cached:
            wanted.write_text("" if corrupt else "6.6.102-5.2.alnx4", encoding="utf-8")
        return self._run_bash(
            f"""
            source "{SCRIPT}"
            OUTPUT_DIR="{out}"
            LOG_FILE="{root}/build.log"
            KERNEL_VERSION=6.6.102-5.2.alnx4.aarch64
            yumdownloader() {{
                echo "$*" > "{root}/download"
                echo 6.6.102-5.2.alnx4 > "{wanted}"
            }}
            rpm() {{
                case "$1" in
                    -qp) echo "{header}" ;;
                    -qpl) echo "{spec}" ;;
                    -ivh)
                        printf '%s\\n' "$@" > "{root}/extract"
                        # A configured _specdir can be independent of _topdir.
                        local specdir="{root}/custom-specs"
                        for arg in "$@"; do
                            case "$arg" in
                                "_specdir "*) specdir="${{arg#_specdir }}" ;;
                                *.src.rpm)
                                    [ -s "$arg" ] || return 1
                                    cat "$arg" > "$specdir/kernel.spec"
                                    ;;
                            esac
                        done
                        ;;
                    *) return 9 ;;
                esac
            }}
            rpmbuild() {{
                echo "$1 $(cat "$2")" >> "{root}/build"
            }}
            build_srpm
            """
        )

    def test_srpm_uses_only_the_requested_source_release(self):
        for cached in (True, False):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                result = self._select_srpm(root, cached=cached)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                download = root / "download"
                if cached:
                    self.assertFalse(download.exists())
                else:
                    self.assertIn("kernel-6.6.102-5.2.alnx4", download.read_text().split())
                extracted = (root / "extract").read_text().splitlines()
                self.assertEqual(
                    [Path(arg).name for arg in extracted if arg.endswith(".rpm")],
                    ["kernel-6.6.102-5.2.alnx4.src.rpm"],
                )
                self.assertEqual(
                    (root / "build").read_text().splitlines(),
                    ["-bp 6.6.102-5.2.alnx4", "-bc 6.6.102-5.2.alnx4"],
                )

    def test_srpm_does_not_build_a_stale_spec_on_failure(self):
        for failure in (
            {"header": "kernel-6.6.200-7.alnx4:1"},
            {"header": "kernel-6.6.102-5.2.alnx4:(none)"},
            {"spec": "other.spec"},
            {"corrupt": True},
        ):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                result = self._select_srpm(root, **failure)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse((root / "build").exists())
                self.assertEqual((root / "extract").exists(), "corrupt" in failure)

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
                            printf 'archive-bytes' > "linux-{version}.tar.xz"
                        }}
                        tar() {{ mkdir -p "linux-{version}"; touch "linux-{version}/Makefile"; }}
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
                    printf 'partial-corrupt' > linux-6.13.4.tar.xz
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
                    printf 'valid-bytes' > linux-6.13.4.tar.xz
                }}
                tar() {{ mkdir -p linux-6.13.4; touch linux-6.13.4/Makefile; }}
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
                    mkdir -p linux-6.13.4
                    echo "partial" > linux-6.13.4/broken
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

    def test_retry_sees_only_completed_source_steps(self):
        for step in ("wget", "tar"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                work = Path(td) / "cache with spaces"
                archive = work / "linux-6.13.4.tar.xz"
                source = work / "linux-6.13.4"
                # Both tools write relative to their current directory. Exit the
                # shell mid-step, before the caller can handle a failure status.
                build = f"""
                    source "{SCRIPT}"
                    WORK_DIR="{work}"
                    LOG_FILE="{td}/build.log"
                    KERNEL_VERSION=6.13.4
                    IMAGE_TARGET=bzImage
                    wget() {{
                        echo wget >> "{td}/calls"
                        echo partial > linux-6.13.4.tar.xz
                        if [ "$stop" = wget ]; then exit 74; fi
                        echo complete > linux-6.13.4.tar.xz
                    }}
                    tar() {{
                        echo tar >> "{td}/calls"
                        grep -qx complete "$2" || return 1
                        mkdir linux-6.13.4
                        if [ "$stop" = tar ]; then exit 74; fi
                        touch linux-6.13.4/Makefile linux-6.13.4/ready
                    }}
                    make() {{ test -f ready; }}
                    build_upstream
                """
                failed = self._run_bash(f"stop={step}\n" + build)
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(archive.exists(), step == "tar")
                self.assertFalse(source.exists())

                retry = self._run_bash("stop=\n" + build)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertTrue((source / "ready").exists())
                calls = (Path(td) / "calls").read_text().splitlines()
                self.assertEqual(calls, ["wget", step, "tar"])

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

    def test_install_srpm_rejects_missing_rpms_and_handles_spaced_output_dir(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "rpmbuild with spaces"
            rpm_dir = out_dir / "RPMS" / "aarch64"
            rpm_dir.mkdir(parents=True)
            rpm_log = tmp / "rpm_args.log"
            common = (
                f'set -eo pipefail; source "{SCRIPT}"; OUTPUT_DIR="{out_dir}"; ARCH="aarch64"; '
                f'LOG_FILE="{tmp}/install.log"; SUDO_CMD=""; '
                f'rpm() {{ printf "%s\\n" "$@" >> "{rpm_log}"; }}; '
                f'grub2-mkconfig() {{ return 0; }}; install_kernel "srpm"'
            )
            missing = self._run_bash(common)
            missing_out = missing.stdout + missing.stderr
            self.assertEqual(missing.returncode, 1, msg=missing_out)
            self.assertIn(f"No kernel RPM packages found in {rpm_dir}/", missing_out)
            self.assertFalse(rpm_log.exists())

            pkg = rpm_dir / "kernel-6.6.102-5.2.alnx4.aarch64.rpm"
            pkg.write_bytes(b"stub-rpm")
            present = self._run_bash(common)
            self.assertEqual(present.returncode, 0, msg=present.stdout + present.stderr)
            self.assertEqual(rpm_log.read_text(encoding="utf-8").splitlines(), ["-ivh", str(pkg)])

    def test_build_srpm_rejects_invalid_and_traversal_versions_before_download(self):
        cases = (
            ("../evil", "6.6.102-5.2.alnx4.x86_64"),
            ("6.6.102/../../evil", "6.6.102-5.2.alnx4.x86_64"),
            (".x86_64", "6.6.102-5.2.alnx4.x86_64"),
            (".aarch64", "6.6.102-5.2.alnx4.x86_64"),
            ("-6.6.102", "6.6.102-5.2.alnx4.x86_64"),
            ("6.6.102;id", "6.6.102-5.2.alnx4.x86_64"),
            ("6.6.102*", "6.6.102-5.2.alnx4.x86_64"),
            ("latest", ""),
            ("latest", "../evil"),
        )
        for kernel_ver, uname_ver in cases:
            with self.subTest(kernel_ver=kernel_ver, uname_ver=uname_ver), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                called = tmp / "called"
                res = self._run_bash(
                    f"""
                    set -eo pipefail
                    source "{SCRIPT}"
                    OUTPUT_DIR="{tmp}/rpmbuild"
                    LOG_FILE="{tmp}/srpm.log"
                    KERNEL_VERSION={kernel_ver!r}
                    PARALLEL_JOBS="2"
                    uname() {{ printf '%s\\n' {uname_ver!r}; }}
                    yumdownloader() {{ echo yumdownloader >> "{called}"; return 0; }}
                    rpm() {{ echo rpm >> "{called}"; return 0; }}
                    rpmbuild() {{ echo rpmbuild >> "{called}"; return 0; }}
                    build_srpm
                    """
                )
                self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
                if kernel_ver == "latest":
                    self.assertIn("invalid running kernel version", res.stdout + res.stderr)
                else:
                    self.assertIn("Invalid kernel version", res.stdout + res.stderr)
                self.assertFalse(called.exists())
                self.assertFalse((tmp / "rpmbuild").exists())


if __name__ == "__main__":
    unittest.main()
