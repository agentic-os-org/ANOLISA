#!/usr/bin/env python3
"""Regression tests for kernel-dev setup failures and successful setup.

These tests drive a path-redirected copy of the real script (fake
``/etc/os-release``, fake ``/lib/modules/$KERNEL_VER/build``, stubbed
``uname``/``yum``/``sudo``) under a mock PATH that contains only the tools the
script needs, so package failures and the presence or absence of gcc are
fully controlled. No network, no root, no package installation.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "setup.sh"
)

KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
GCC_VERSION_LINE = "gcc (GCC) 12.3.1 20230508 (Anolis 12.3.1-1.alnx4)"

# External commands the script calls besides the ones stubbed below.
REAL_TOOLS = ("grep", "cut", "head", "readlink", "dirname")

UNAME_STUB = """#!/bin/sh
case "$1" in
    -m) echo x86_64 ;;
    -r) echo %s ;;
    *)  echo unknown ;;
esac
""" % KERNEL_VER

PKG_MGR_STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$YUM_LOG"
printf '%s %s\\n' "${0##*/}" "$*" >> "$PKG_LOG"
case "$3" in
    kernel-devel-*) exit "$KERNEL_INSTALL_STATUS" ;;
    *) exit "$COMMON_INSTALL_STATUS" ;;
esac
"""

SUDO_STUB = """#!/bin/sh
exec "$@"
"""

GCC_STUB = """#!/bin/sh
echo '%s'
echo 'Copyright (C) 2022 Free Software Foundation, Inc.'
""" % GCC_VERSION_LINE

MAKE_STUB = """#!/bin/sh
echo 'GNU Make 4.3'
"""

KMOD_STUB = """#!/bin/sh
echo 'kmod version 28'
"""


def build_env(
    root: Path,
    with_gcc: bool,
    *,
    build_dir_mode: str = "dir",
    uname_stub: str = UNAME_STUB,
    gcc_stub: str = GCC_STUB,
    make_stub: str = MAKE_STUB,
    kmod_stub: str = KMOD_STUB,
    with_make: bool = True,
    with_kmod: bool = True,
    pkg_managers: tuple[str, ...] = ("yum",),
) -> Path:
    """Create the redirected filesystem plus a hermetic mock PATH."""
    bindir = root / "bin"
    bindir.mkdir()

    stubs = [
        ("uname", uname_stub),
        ("sudo", SUDO_STUB),
        *((mgr, PKG_MGR_STUB) for mgr in pkg_managers),
    ]
    if with_make:
        stubs.append(("make", make_stub))
    if with_kmod:
        stubs.append(("kmod", kmod_stub))
    for name, body in stubs:
        stub = bindir / name
        stub.write_text(body)
        stub.chmod(0o755)

    if with_gcc:
        gcc = bindir / "gcc"
        gcc.write_text(gcc_stub)
        gcc.chmod(0o755)

    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real:
            os.symlink(real, bindir / tool)

    etc = root / "etc"
    etc.mkdir()
    (etc / "os-release").write_text(
        'NAME="Alibaba Cloud Linux"\n'
        'ID="alinux"\n'
        f'PRETTY_NAME="Alibaba Cloud Linux (alinux) 4.0"\n'
        'VERSION_ID="4.0"\n'
    )

    build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
    build_dir.parent.mkdir(parents=True)
    if build_dir_mode == "dir":
        build_dir.mkdir()
        (build_dir / "Makefile").write_text("# stub kernel build tree\n")
    elif build_dir_mode == "valid_symlink":
        target = root / "usr" / "src" / "kernels" / KERNEL_VER
        target.mkdir(parents=True)
        (target / "Makefile").write_text("# stub kernel build tree\n")
        build_dir.symlink_to(target, target_is_directory=True)
    elif build_dir_mode == "dangling_symlink":
        build_dir.symlink_to(root / "usr" / "src" / "kernels" / KERNEL_VER)
    elif build_dir_mode == "symlink_to_file":
        not_a_dir = root / "not-a-build-dir"
        not_a_dir.write_text("regular file\n")
        build_dir.symlink_to(not_a_dir)
    elif build_dir_mode == "empty_dir":
        build_dir.mkdir()
    elif build_dir_mode == "missing":
        pass
    elif build_dir_mode == "unreadable_makefile":
        build_dir.mkdir()
        makefile = build_dir / "Makefile"
        makefile.write_text("# stub kernel build tree\n")
        makefile.chmod(0o000)
    elif build_dir_mode == "unreadable_dir":
        build_dir.mkdir()
        (build_dir / "Makefile").write_text("# stub kernel build tree\n")
        build_dir.chmod(0o000)
    elif build_dir_mode == "broken_makefile_symlink":
        build_dir.mkdir()
        (build_dir / "Makefile").symlink_to(root / "usr" / "src" / "missing-Kbuild")
    else:
        raise ValueError(f"unsupported build_dir_mode: {build_dir_mode}")

    return bindir


def redirected_script(root: Path) -> Path:
    """Copy setup.sh with its absolute paths pointed into the fake root."""
    source = SETUP_SH.read_text()
    source = source.replace("/etc/os-release", str(root / "etc" / "os-release"))
    source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    target = root / "setup-under-test.sh"
    target.write_text(source)
    target.chmod(0o755)
    shutil.copy(SETUP_SH.with_name("packages.sh"), root)
    return target


def run_setup(
    root: Path,
    with_gcc: bool,
    bash: str,
    *,
    common_install_status: int = 0,
    kernel_install_status: int = 0,
    build_dir_mode: str = "dir",
    uname_stub: str = UNAME_STUB,
    gcc_stub: str = GCC_STUB,
    make_stub: str = MAKE_STUB,
    kmod_stub: str = KMOD_STUB,
    with_make: bool = True,
    with_kmod: bool = True,
    pkg_managers: tuple[str, ...] = ("yum",),
    kernel_build_dir: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the redirected setup.sh with PATH limited to the mock bin dir."""
    bindir = build_env(
        root,
        with_gcc,
        build_dir_mode=build_dir_mode,
        uname_stub=uname_stub,
        gcc_stub=gcc_stub,
        make_stub=make_stub,
        kmod_stub=kmod_stub,
        with_make=with_make,
        with_kmod=with_kmod,
        pkg_managers=pkg_managers,
    )
    script = redirected_script(root)
    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
        "YUM_LOG": str(root / "yum.log"),
        "PKG_LOG": str(root / "pkg.log"),
        "COMMON_INSTALL_STATUS": str(common_install_status),
        "KERNEL_INSTALL_STATUS": str(kernel_install_status),
    }
    if kernel_build_dir is not None:
        env["KERNEL_BUILD_DIR"] = kernel_build_dir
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


class TestKernelDevSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SETUP_SH.is_file():
            raise unittest.SkipTest(f"missing script: {SETUP_SH}")
        missing = [t for t in REAL_TOOLS if not shutil.which(t)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_missing_gcc_fails_setup(self):
        """No gcc on PATH must abort setup instead of reporting success."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(Path(tmp), with_gcc=False, bash=self.bash)

        self.assertNotEqual(
            proc.returncode,
            0,
            "setup.sh exited 0 with no gcc on PATH; output:\n" + proc.stdout,
        )
        self.assertNotIn(
            "Setup Complete",
            proc.stdout,
            "setup.sh declared success over a missing compiler",
        )
        self.assertIn("gcc not found", proc.stdout + proc.stderr)

    def test_setup_checks_the_compiler_version_not_the_distro_release(self):
        for banner, expected in (
            ("gcc (Ubuntu 9.5.0-1ubuntu1~22.04) 9.5.0", 1),
            ("gcc (GCC) 8.5.0 20210514 (Red Hat 8.5.0-22)", 1),
            ("gcc (GCC) 10.0.0", 0),
        ):
            with self.subTest(banner=banner), tempfile.TemporaryDirectory() as tmp:
                proc = run_setup(
                    Path(tmp), with_gcc=True, bash=self.bash,
                    gcc_stub=f"#!/bin/sh\necho '{banner}'\n",
                )
                self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
                if expected:
                    self.assertIn("GCC >= 10.0 required", proc.stderr)
                    self.assertIn(banner, proc.stderr)
                    self.assertNotIn("Setup Complete!", proc.stdout)
                else:
                    self.assertIn("Setup Complete!", proc.stdout)

    def test_present_gcc_completes_setup(self):
        """With gcc on PATH the compiler line and the summary still appear."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash)
            installs = (root / "yum.log").read_text().splitlines()

        self.assertEqual(
            proc.returncode,
            0,
            "setup.sh failed with gcc available; output:\n" + proc.stdout + proc.stderr,
        )
        self.assertIn(GCC_VERSION_LINE, proc.stdout)
        self.assertEqual(len(installs), 2)
        self.assertIn("Common packages installed", proc.stdout)
        self.assertIn("Setup Complete", proc.stdout)

    def test_common_package_failure_stops_setup(self) -> None:
        """Existing GCC and build files must not hide a failed installation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(
                root, with_gcc=True, bash=self.bash, common_install_status=1
            )
            installs = (root / "yum.log").read_text().splitlines()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Failed to install common packages", proc.stderr)
        self.assertEqual(len(installs), 1, installs)
        self.assertTrue(installs[0].startswith("install -y gcc "), installs)
        self.assertNotIn("Common packages installed", output)
        self.assertNotIn("Setup Complete", output)
        self.assertNotIn("Your kernel development environment is ready", output)

    def test_kernel_package_failure_stops_setup(self) -> None:
        """The existing kernel-package failure gate remains fatal."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(
                root, with_gcc=True, bash=self.bash, kernel_install_status=1
            )
            installs = (root / "yum.log").read_text().splitlines()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(len(installs), 2, installs)
        self.assertIn(f"kernel-devel-{KERNEL_VER}", installs[1])
        self.assertIn("Common packages installed", output)
        self.assertIn("Failed to install kernel-devel packages", output)
        self.assertNotIn("Kernel development packages installed", output)
        self.assertNotIn("Setup Complete", output)
        self.assertNotIn("Your kernel development environment is ready", output)

    def test_dangling_build_symlink_fails_setup(self) -> None:
        """A broken /lib/modules/<ver>/build symlink must fail setup."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                build_dir_mode="dangling_symlink",
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("broken", output)
        self.assertNotIn("Setup Complete", output)

    def test_symlink_to_regular_file_fails_setup(self) -> None:
        """A build symlink targeting a non-directory file must fail setup."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                build_dir_mode="symlink_to_file",
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("not a directory", output)
        self.assertNotIn("Setup Complete", output)

    def test_empty_build_directory_without_makefile_fails_setup(self) -> None:
        """An empty build directory lacking Kbuild Makefile must fail setup."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                build_dir_mode="empty_dir",
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Makefile", output)
        self.assertNotIn("Setup Complete", output)

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_unreadable_build_makefile_fails_setup(self) -> None:
        """A mode-000 Kbuild Makefile must abort instead of reporting success."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash, build_dir_mode="unreadable_makefile")
            os.chmod(root / "lib" / "modules" / KERNEL_VER / "build" / "Makefile", 0o644)

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Makefile is not readable", proc.stderr)
        self.assertNotIn("Setup Complete", proc.stdout)
        self.assertNotIn("environment is ready", proc.stdout)

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_unreadable_build_directory_fails_setup(self) -> None:
        """A build directory this process cannot search must abort."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash, build_dir_mode="unreadable_dir")
            os.chmod(root / "lib" / "modules" / KERNEL_VER / "build", 0o755)

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("not accessible", proc.stderr)
        self.assertNotIn("Setup Complete", proc.stdout)

    def test_broken_build_makefile_symlink_fails_setup(self) -> None:
        """A dangling Makefile symlink must be named instead of reported as success."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp), with_gcc=True, bash=self.bash, build_dir_mode="broken_makefile_symlink"
            )

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Makefile symlink is broken", proc.stderr)
        self.assertNotIn("Setup Complete", proc.stdout)

    def test_missing_build_directory_fails_setup(self) -> None:
        """A missing build directory must fail setup cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                build_dir_mode="missing",
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("not found", output)
        self.assertNotIn("Setup Complete", output)

    def test_valid_build_symlink_completes_setup(self) -> None:
        """A valid symlink to a populated kernel build directory must pass."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_setup(
                root,
                with_gcc=True,
                bash=self.bash,
                build_dir_mode="valid_symlink",
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn(str(root / "usr" / "src" / "kernels" / KERNEL_VER), proc.stdout)
        self.assertIn("Setup Complete", proc.stdout)

    def test_failing_gcc_version_probe_fails_setup(self) -> None:
        """A gcc binary on PATH whose --version exits non-zero must fail setup."""
        failing_gcc = "#!/bin/sh\necho 'gcc: error while loading shared libraries' >&2\nexit 127\n"
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                gcc_stub=failing_gcc,
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("gcc --version failed", proc.stderr)
        self.assertNotIn("Setup Complete", output)

    def test_empty_gcc_version_output_fails_setup(self) -> None:
        """A gcc binary that exits 0 without printing a version line must fail setup."""
        empty_gcc = "#!/bin/sh\nexit 0\n"
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                gcc_stub=empty_gcc,
            )

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("gcc --version failed", proc.stderr)
        self.assertNotIn("Setup Complete", output)

    def test_whitespace_only_gcc_version_line_fails_setup(self) -> None:
        """Whitespace-only first lines must not be reported as a compiler version."""
        cases = {
            "spaces": "#!/bin/sh\nprintf '   \\n'\n",
            "tabs": "#!/bin/sh\nprintf '\\t\\n'\n",
            "blank-first-line": (
                "#!/bin/sh\n"
                "printf '\\n%s\\n' 'gcc (GCC) 12.3.1 20230508'\n"
            ),
        }
        for label, gcc_stub in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                proc = run_setup(
                    Path(tmp),
                    with_gcc=True,
                    bash=self.bash,
                    gcc_stub=gcc_stub,
                )
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn("gcc --version failed", proc.stderr)
                self.assertNotIn("Setup Complete", output)

    def test_old_make_fails_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                make_stub="#!/bin/sh\necho 'GNU Make 3.82'\n",
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Make >= 4.0 required", output)
        self.assertNotIn("Setup Complete", output)

    def test_failing_make_probe_fails_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                make_stub="#!/bin/sh\nexit 127\n",
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("make --version failed", output)
        self.assertNotIn("Setup Complete", output)

    def test_missing_make_fails_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp), with_gcc=True, bash=self.bash, with_make=False
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("make not found", output)
        self.assertNotIn("Setup Complete", output)

    def test_failing_kmod_probe_fails_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                kmod_stub="#!/bin/sh\nexit 127\n",
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("kmod --version failed", output)
        self.assertNotIn("Setup Complete", output)

    def test_missing_kmod_fails_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp), with_gcc=True, bash=self.bash, with_kmod=False
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("kmod not found", output)
        self.assertNotIn("Setup Complete", output)

    def test_minimum_make_and_kmod_pass_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                make_stub="#!/bin/sh\necho 'GNU Make 4.0'\n",
                kmod_stub="#!/bin/sh\necho 'kmod version 28'\n",
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("Make: GNU Make 4.0", output)
        self.assertIn("Kmod: kmod version 28", output)
        self.assertIn("Setup Complete", output)

    def test_dnf_only_host_completes_setup(self) -> None:
        """A host providing dnf without yum must complete setup using dnf."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash, pkg_managers=("dnf",))
            calls = (root / "pkg.log").read_text().splitlines()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("dnf install -y gcc "), calls)
        self.assertIn(f"dnf install -y kernel-devel-{KERNEL_VER}", calls[1])
        self.assertIn("Setup Complete", proc.stdout)

    def test_prefers_dnf_over_yum_when_both_available(self) -> None:
        """When both dnf and yum exist on PATH, setup.sh should invoke dnf."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(
                root, with_gcc=True, bash=self.bash, pkg_managers=("dnf", "yum")
            )
            calls = (root / "pkg.log").read_text().splitlines()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(all(line.startswith("dnf ") for line in calls), calls)

    def test_missing_rpm_package_managers_fails_cleanly(self) -> None:
        """Missing both dnf and yum must fail early with an explicit error."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash, pkg_managers=())
            pkg_log_exists = (root / "pkg.log").exists()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("dnf or yum", proc.stderr)
        self.assertFalse(pkg_log_exists)
        self.assertNotIn("Installing common packages", output)
        self.assertNotIn("Setup Complete", output)

    def test_dnf_remediation_hint_on_gcc_failure(self) -> None:
        """GCC verification hints should reference dnf when dnf was selected."""
        with tempfile.TemporaryDirectory() as tmp:
            proc_missing = run_setup(
                Path(tmp), with_gcc=False, bash=self.bash, pkg_managers=("dnf",)
            )
        self.assertEqual(proc_missing.returncode, 1)
        self.assertIn("dnf install -y gcc", proc_missing.stdout + proc_missing.stderr)

        failing_gcc = "#!/bin/sh\nexit 127\n"
        with tempfile.TemporaryDirectory() as tmp:
            proc_broken = run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                gcc_stub=failing_gcc,
                pkg_managers=("dnf",),
            )
        self.assertEqual(proc_broken.returncode, 1)
        self.assertIn("dnf reinstall -y gcc", proc_broken.stderr)

    def test_option_like_kernel_build_dir_resolves_as_a_path(self) -> None:
        """A relative KERNEL_BUILD_DIR such as --help must not reach readlink as an option."""
        for name in ("--help", "--version"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                build = root / name
                build.mkdir()
                (build / "Makefile").write_text("# stub kernel build tree\n")
                proc = run_setup(
                    root, with_gcc=True, bash=self.bash, kernel_build_dir=name
                )
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 0, output)
                self.assertIn(f"Kernel build directory: {build}", proc.stdout)
                self.assertNotIn("Usage: readlink", proc.stdout)
                self.assertIn("Setup Complete!", proc.stdout)

    def test_newline_kernel_build_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = "bad\nbuild"
            build = root / name
            build.mkdir()
            (build / "Makefile").write_text("# stub kernel build tree\n")
            proc = run_setup(
                root, with_gcc=True, bash=self.bash, kernel_build_dir=name
            )
            output = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0, output)
            self.assertIn("must not contain newlines", proc.stderr)
            self.assertNotIn("Setup Complete!", proc.stdout)

    def test_c1_control_kernel_build_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(
                root,
                with_gcc=True,
                bash=self.bash,
                kernel_build_dir="missing\u009b[31m",
            )
            output = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0, output)
            self.assertIn("must not contain newlines or control characters", proc.stderr)
            self.assertNotIn("Setup Complete!", proc.stdout)

    @unittest.skipIf(os.name == "nt", "raw byte environment values are POSIX-only")
    def test_raw_c1_and_invalid_utf8_kernel_build_dirs_are_rejected(self) -> None:
        for raw in (os.fsdecode(b"missing\x9b[31m"), os.fsdecode(b"missing\xff[31m")):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                proc = run_setup(
                    root,
                    with_gcc=True,
                    bash=self.bash,
                    kernel_build_dir=raw,
                )
                output = proc.stdout + proc.stderr
                self.assertNotEqual(proc.returncode, 0, output)
                self.assertIn(
                    "must not contain newlines or control characters", proc.stderr
                )
                self.assertNotIn("Setup Complete!", proc.stdout)

    def test_backslash_kernel_build_dir_is_printed_literally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = r"build\ndir"
            build = root / name
            build.mkdir()
            (build / "Makefile").write_text("# stub kernel build tree\n")
            proc = run_setup(
                root, with_gcc=True, bash=self.bash, kernel_build_dir=name
            )
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            self.assertIn(f"Kernel build directory: {build}", proc.stdout)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class TestSetupBuildLinks(unittest.TestCase):
    """Exercise the default module link and Step 5 ordering with the RPM fixture."""

    def test_default_link_checks_the_physical_install_prefix(self) -> None:
        for prefix, override in (("usr\tlocal", None), ("usr\nlocal", "")):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / prefix).mkdir()
                (root / "usr").symlink_to(prefix)
                proc = run_setup(
                    root, True, shutil.which("bash"), build_dir_mode="valid_symlink",
                    kernel_build_dir=override,
                )
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("must not contain newlines or control", proc.stderr)
                self.assertNotIn(prefix, proc.stdout + proc.stderr)
                self.assertNotIn("Setup Complete!", proc.stdout)

    def test_default_link_displays_the_real_kernel_tree(self) -> None:
        for prefix in ("local headers", r"local\ntree"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / prefix).mkdir()
                (root / "usr").symlink_to(prefix)
                proc = run_setup(
                    root, True, shutil.which("bash"), build_dir_mode="valid_symlink",
                )
                tree = root / prefix / "src" / "kernels" / KERNEL_VER
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"Kernel build directory: {tree}\n", proc.stdout)
                self.assertIn("Setup Complete!", proc.stdout)

    def test_bad_target_stops_after_install_before_version_probes(self) -> None:
        probe = '#!/bin/sh\necho "$0" >> "$HOME/probes"\nexit 1\n'
        for manager in ("dnf", "yum"):
            with self.subTest(manager=manager), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                tree = root / "headers\rdebug"
                tree.mkdir()
                (tree / "Makefile").touch()
                (root / "current").symlink_to(tree)
                proc = run_setup(
                    root, True, shutil.which("bash"), kernel_build_dir="current",
                    gcc_stub=probe, make_stub=probe, kmod_stub=probe,
                    pkg_managers=(manager,),
                )
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("control characters", proc.stderr)
                self.assertEqual(len((root / "pkg.log").read_text().splitlines()), 2)
                self.assertFalse((root / "probes").exists())

    def test_makefile_errors_still_identify_the_supplied_link(self) -> None:
        for broken, error in ((False, "missing Makefile"), (True, "symlink is broken")):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                tree = root / "unfinished\ntree"
                tree.mkdir()
                if broken:
                    (tree / "Makefile").symlink_to("missing")
                (root / "current").symlink_to(tree)
                proc = run_setup(root, True, shutil.which("bash"), kernel_build_dir="current")
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(error, proc.stderr)
                self.assertIn("current", proc.stderr)
                self.assertNotIn(tree.name, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
