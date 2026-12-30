#!/usr/bin/env python3
"""Regression tests for kernel-dev verify-env.sh environment checks.

Drives a path-redirected copy of verify-env.sh under a hermetic mock PATH
(stubbed uname/rpm/gcc/cc/make/kmod/git/ccache, redirected /etc/os-release,
/lib/modules/, and /usr/include/linux) so symlink and directory validation is
tested without host privileges or kernel-devel packages.
"""

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

VERIFY_ENV_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "verify-env.sh"
)

KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
REAL_TOOLS = ("grep", "cut", "head", "readlink", "ls", "wc", "mktemp", "cat", "rm", "dirname")


def build_env(root: Path, *, build_dir_mode: str) -> Path:
    bindir = root / "bin"
    bindir.mkdir()

    gcc_plugin_dir = root / "gcc-plugin"
    gcc_plugin_dir.mkdir()

    stubs = {
        "uname": (
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  -m) echo x86_64 ;;\n"
            f"  -r) echo {KERNEL_VER} ;;\n"
            "  *)  echo Linux ;;\n"
            "esac\n"
        ),
        "rpm": (
            "#!/bin/sh\n"
            'echo "1.0.0"\n'
            "exit 0\n"
        ),
        "gcc": (
            "#!/bin/sh\n"
            'if [ "$1" = "-print-file-name=plugin" ]; then\n'
            f'  echo "{gcc_plugin_dir}"\n'
            "  exit 0\n"
            "fi\n"
            'echo "gcc (GCC) 12.3.1"\n'
        ),
        "cc": "#!/bin/sh\nexit 0\n",
        "make": (
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            '  echo "GNU Make 4.3"\n'
            "  exit 0\n"
            "fi\n"
            "echo module > test_module.ko\n"
            "exit 0\n"
        ),
        "kmod": '#!/bin/sh\necho "kmod version 28"\n',
        "git": '#!/bin/sh\necho "git version 2.43.0"\n',
        "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
    }
    for name, body in stubs.items():
        stub = bindir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)

    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real:
            os.symlink(real, bindir / tool)

    etc = root / "etc"
    etc.mkdir()
    (etc / "os-release").write_text(
        'NAME="Alibaba Cloud Linux"\n'
        'ID="alinux"\n'
        'PRETTY_NAME="Alibaba Cloud Linux (alinux) 4.0"\n'
        'VERSION_ID="4.0"\n',
        encoding="utf-8",
    )

    headers = root / "usr" / "include" / "linux"
    headers.mkdir(parents=True)
    (headers / "version.h").write_text("#define LINUX_VERSION_CODE 0\n", encoding="utf-8")

    build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
    build_dir.parent.mkdir(parents=True)
    if build_dir_mode == "valid_symlink":
        target = root / "usr" / "src" / "kernels" / KERNEL_VER
        target.mkdir(parents=True)
        (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
        (target / "Module.symvers").write_text("", encoding="utf-8")
        build_dir.symlink_to(target, target_is_directory=True)
    elif build_dir_mode == "symlink_target_with_newline":
        target = root / "usr" / "src" / "kernels" / f"{KERNEL_VER}\nINJECTED"
        target.mkdir(parents=True)
        (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
        (target / "Module.symvers").write_text("", encoding="utf-8")
        build_dir.symlink_to(target, target_is_directory=True)
    elif build_dir_mode == "dangling_symlink":
        build_dir.symlink_to(root / "usr" / "src" / "kernels" / KERNEL_VER)
    elif build_dir_mode == "symlink_to_file":
        not_a_dir = root / "not-a-build-dir"
        not_a_dir.write_text("file\n", encoding="utf-8")
        build_dir.symlink_to(not_a_dir)
    elif build_dir_mode == "empty_dir":
        build_dir.mkdir()
    elif build_dir_mode == "broken_makefile_symlink":
        build_dir.mkdir()
        (build_dir / "Makefile").symlink_to(root / "usr" / "src" / "missing-Kbuild")
    elif build_dir_mode == "makefile_directory":
        build_dir.mkdir()
        (build_dir / "Makefile").mkdir()
    elif build_dir_mode == "no_symvers":
        build_dir.mkdir()
        (build_dir / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
    elif build_dir_mode == "missing":
        pass
    else:
        raise ValueError(f"unsupported build_dir_mode: {build_dir_mode}")

    return bindir


def run_verify_env(
    root: Path,
    bash: str,
    *,
    build_dir_mode: str,
    plugin_headers=("gcc-plugin.h", "plugin-version.h"),
    probe=None,
    empty_module=False,
    make_log=None,
    rpm_missing=(),
    env_extra=None,
    uname_release=None,
    uname_machine=None,
) -> subprocess.CompletedProcess[str]:
    bindir = build_env(root, build_dir_mode=build_dir_mode)
    if uname_release is not None or uname_machine is not None:
        uname = bindir / "uname"
        machine = "x86_64" if uname_machine is None else uname_machine
        release = KERNEL_VER if uname_release is None else uname_release
        uname.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            f"  -m) printf '%s\\n' {shlex.quote(machine)} ;;\n"
            f"  -r) printf '%s\\n' {shlex.quote(release)} ;;\n"
            "  *)  echo Linux ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        uname.chmod(0o755)
    include = root / "gcc-plugin" / "include"
    if plugin_headers:
        include.mkdir()
    for header in plugin_headers:
        (include / header).write_text("/* plugin header */\n", encoding="utf-8")
    if rpm_missing:
        rpm = bindir / "rpm"
        cases = "".join(f"    {shlex.quote(pkg)}) exit 1 ;;\n" for pkg in rpm_missing)
        rpm.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  case \"$arg\" in\n"
            f"{cases}"
            "  esac\n"
            "done\n"
            "echo \"1.0.0\"\n"
            "exit 0\n",
            encoding="utf-8",
        )
    if empty_module:
        make = bindir / "make"
        make.write_text(make.read_text().replace("echo module >", ": >"))
    if make_log is not None:
        make = bindir / "make"
        make.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            '  echo "GNU Make 4.3"\n'
            "  exit 0\n"
            "fi\n"
            f'printf "%s\\n" "$*" >> "{make_log}"\n'
            "echo module > test_module.ko\n"
            "exit 0\n",
            encoding="utf-8",
        )
    if probe is not None:
        # Only override --version: a successful mock build must not hide a bad probe.
        tool, banner, status = probe
        stub = bindir / tool
        stub.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            f"  printf '%s\\n' {shlex.quote(banner)}\n"
            f"  exit {status}\n"
            "fi\n" + stub.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    source = VERIFY_ENV_SH.read_text(encoding="utf-8")
    source = source.replace("/etc/os-release", str(root / "etc" / "os-release"))
    source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    source = source.replace(
        "/usr/include/linux", str(root / "usr" / "include" / "linux")
    )
    script = root / "verify-env-under-test.sh"
    script.write_text(source, encoding="utf-8")
    script.chmod(0o755)
    shutil.copy(VERIFY_ENV_SH.with_name("packages.sh"), root)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "TMPDIR": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [bash, str(script)],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )


class TestKernelDevVerifyEnv(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not VERIFY_ENV_SH.is_file():
            raise unittest.SkipTest(f"missing script: {VERIFY_ENV_SH}")
        missing = [t for t in REAL_TOOLS if not shutil.which(t)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_interrupted_probe_reaps_make_before_cleanup(self) -> None:
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                self._interrupt_build(sig, ignore_term=False)
        self._interrupt_build(signal.SIGTERM, ignore_term=True)

    def _interrupt_build(self, sig: signal.Signals, *, ignore_term: bool) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir = build_env(root, build_dir_mode="valid_symlink")
            scratch = root / "scratch"
            scratch.mkdir()
            sleep = shutil.which("sleep")
            if not sleep:
                self.skipTest("requires sleep")
            (bindir / "sleep").symlink_to(sleep)
            handler = "trap '' TERM\n" if ignore_term else ""
            (bindir / "make").write_text(
                "#!/bin/sh\n"
                'if [ "$1" = --version ]; then echo "GNU Make 4.3"; exit 0; fi\n'
                f"{handler}"
                'echo $$ > "$HOME/make.pid"\n'
                "exec sleep 30\n",
                encoding="utf-8",
            )
            env = {
                "PATH": str(bindir),
                "HOME": str(root),
                "TMPDIR": str(scratch),
                "LC_ALL": "C",
                "OS_RELEASE_FILE": str(root / "etc/os-release"),
                "KERNEL_HEADERS_DIR": str(root / "usr/include/linux"),
                "KERNEL_BUILD_DIR": str(root / "lib/modules" / KERNEL_VER / "build"),
            }
            with subprocess.Popen(
                [self.bash, str(VERIFY_ENV_SH)],
                cwd=root,
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as proc:
                try:
                    pidfile = root / "make.pid"
                    deadline = time.monotonic() + 5
                    while not pidfile.exists() or not pidfile.stat().st_size:
                        self.assertIsNone(proc.poll(), "exited before the test build")
                        self.assertLess(time.monotonic(), deadline, "make not ready")
                        time.sleep(0.01)
                    pid = int(pidfile.read_text(encoding="utf-8"))
                    self.assertEqual(os.getpgid(pid), proc.pid)
                    proc.send_signal(sig)
                    self.assertEqual(proc.wait(timeout=5), 128 + sig)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                    self.assertEqual(list(scratch.iterdir()), [])
                except BaseException:
                    # Clean up only this test session if the assertion fails.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    raise

    def test_valid_build_symlink_passes_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="valid_symlink")

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Build directory exists:", proc.stdout)
        self.assertIn("Kbuild Makefile exists", proc.stdout)
        self.assertIn("GCC plugin headers available", proc.stdout)
        self.assertIn("Environment is ready for kernel development", proc.stdout)

    def test_incomplete_gcc_plugin_headers_warn_without_blocking_module_build(self):
        for headers in ((), ("gcc-plugin.h",), ("plugin-version.h",)):
            with self.subTest(headers=headers), tempfile.TemporaryDirectory() as tmp:
                proc = run_verify_env(
                    Path(tmp).resolve(),
                    self.bash,
                    build_dir_mode="valid_symlink",
                    plugin_headers=headers,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("GCC plugin headers not found (optional)", proc.stdout)
                self.assertNotIn("GCC plugins available", proc.stdout)
                self.assertNotIn("GCC plugin headers available", proc.stdout)
                self.assertIn("Test module compiled successfully", proc.stdout)

    def test_empty_module_is_not_a_successful_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify_env(
                Path(tmp).resolve(), self.bash, build_dir_mode="valid_symlink", empty_module=True
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Test module compilation produced no output", proc.stdout)
        self.assertNotIn("Test module compiled successfully", proc.stdout)

    def check_probe(self, tool, banner, status, error=None):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify_env(
                Path(tmp).resolve(),
                self.bash,
                build_dir_mode="valid_symlink",
                probe=(tool, banner, status),
            )
        self.assertIn("Test module compiled successfully", proc.stdout)
        self.assertEqual(proc.returncode, int(error is not None), proc.stdout + proc.stderr)
        if error:
            self.assertIn(error, proc.stdout)
            self.assertNotIn("Environment is ready", proc.stdout)
        else:
            self.assertIn("Environment is ready", proc.stdout)

    def test_minimum_tool_versions_pass(self) -> None:
        self.check_probe("gcc", "gcc (GCC) 10.0.0 20200501 (Anolis 10.0.0-1)", 0)
        self.check_probe("make", "GNU Make 4.0\nBuilt for x86_64", 0)

    def test_old_gcc_fails_despite_distribution_numbers(self) -> None:
        self.check_probe("gcc", "gcc (Ubuntu 9.5.0-1~22.04) 9.5.0", 0, "GCC >= 10.0")

    def test_old_make_fails(self) -> None:
        self.check_probe("make", "GNU Make 3.82", 0, "Make >= 4.0")

    def test_failed_probes_do_not_pass_even_with_output(self) -> None:
        for tool, banner in (
            ("gcc", "gcc (GCC) 12.3"),
            ("make", "GNU Make 4.3"),
            ("kmod", "kmod version 28"),
        ):
            with self.subTest(tool=tool):
                self.check_probe(tool, banner, 127, f"{tool} --version failed")

    def test_unknown_banners_do_not_pass(self) -> None:
        with self.subTest(tool="gcc"):
            self.check_probe("gcc", "unknown compiler 14.0", 0, "GCC >= 10.0")
        with self.subTest(tool="make"):
            self.check_probe("make", "GNU Make unknown", 0, "Make >= 4.0")

    def test_build_dir_backslash_escapes_are_printed_literally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build_dir = root / "build\\nINJECTED"
            build_dir.mkdir()
            (build_dir / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
            (build_dir / "Module.symvers").write_text("", encoding="utf-8")
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(build_dir)},
            )
        self.assertIn(f"Build directory exists: {build_dir}", proc.stdout)
        self.assertNotIn("\nINJECTED", proc.stdout)

    def test_tool_version_backslash_escapes_are_printed_literally(self) -> None:
        banner = "gcc (GCC) 12.3.1 \\033[31mred\\033[0m"
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify_env(
                Path(tmp).resolve(),
                self.bash,
                build_dir_mode="valid_symlink",
                probe=("gcc", banner, 0),
            )
        self.assertIn(f"GCC: {banner}", proc.stdout)
        self.assertNotIn("\x1b[31mred", proc.stdout)

    def test_dangling_build_symlink_does_not_report_build_dir_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="dangling_symlink")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("Build directory symlink is broken:", proc.stdout)

    def test_symlink_to_regular_file_does_not_report_build_dir_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="symlink_to_file")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("Build directory is not a directory:", proc.stdout)

    def test_empty_build_dir_still_reports_missing_makefile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="empty_dir")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Build directory exists:", proc.stdout)
        self.assertIn("Kbuild Makefile missing", proc.stdout)

    def test_missing_build_dir_fails_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="missing")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("Build directory not found:", proc.stdout)

    def test_invalid_build_dir_skips_test_compilation(self) -> None:
        for mode, expected in (
            ("dangling_symlink", "Build directory symlink is broken:"),
            ("symlink_to_file", "Build directory is not a directory:"),
            ("empty_dir", "Kbuild Makefile missing"),
            ("missing", "Build directory not found:"),
            ("broken_makefile_symlink", "Kbuild Makefile symlink is broken"),
            ("makefile_directory", "Kbuild Makefile missing"),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                proc = run_verify_env(Path(tmp).resolve(), self.bash, build_dir_mode=mode)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(expected, proc.stdout)
                self.assertIn("Skipping test compilation (build directory path invalid)", proc.stdout)
                self.assertNotIn("Test module compiled successfully", proc.stdout)
                self.assertNotIn("Test module compilation failed", proc.stdout)

    def test_missing_module_symvers_still_compiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify_env(Path(tmp).resolve(), self.bash, build_dir_mode="no_symvers")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Module.symvers missing", proc.stdout)
        self.assertIn("Test module compiled successfully", proc.stdout)

    def test_newline_build_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(root / "bad\nbuild")},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory exists:", proc.stdout)

    def test_invalid_build_dir_does_not_invoke_make(self) -> None:
        for mode in (
            "dangling_symlink",
            "symlink_to_file",
            "empty_dir",
            "missing",
            "broken_makefile_symlink",
            "makefile_directory",
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                log = root / "make.log"
                proc = run_verify_env(root, self.bash, build_dir_mode=mode, make_log=log)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertFalse(log.exists(), f"make invoked for {mode}")

    def test_missing_common_only_packages_fail_verification(self) -> None:
        common_only = ("python3-devel", "git", "dwarves", "wget", "curl")
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify_env(
                Path(tmp).resolve(),
                self.bash,
                build_dir_mode="valid_symlink",
                rpm_missing=common_only + ("ccache",),
            )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        for pkg in common_only:
            self.assertIn(f"{pkg} (missing)", proc.stdout)
        self.assertNotIn("ccache (missing)", proc.stdout)
        self.assertNotIn("Environment is ready", proc.stdout)

    def test_failed_optional_tool_probes_warn_instead_of_passing(self) -> None:
        for tool, banner, status in (
            ("git", "git version 2.43.0", 127),
            ("git", "", 0),
            ("ccache", "ccache version 4.9", 127),
            ("ccache", "", 0),
        ):
            with self.subTest(tool=tool, status=status, banner=banner):
                with tempfile.TemporaryDirectory() as tmp:
                    proc = run_verify_env(
                        Path(tmp).resolve(),
                        self.bash,
                        build_dir_mode="valid_symlink",
                        probe=(tool, banner, status),
                    )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"{tool} --version failed (optional)", proc.stdout)
                if banner:
                    self.assertNotIn(banner, proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
