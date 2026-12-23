#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for kernel-dev verify-env.sh and install-deps.sh edge cases."""

import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
VERIFY_ENV_SH = SCRIPTS_DIR / "verify-env.sh"
INSTALL_DEPS_SH = SCRIPTS_DIR / "install-deps.sh"
KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
VERIFY_REAL_TOOLS = ("grep", "cut", "head", "readlink", "ls", "wc", "mktemp", "cat", "rm")
INSTALL_REAL_TOOLS = ("grep", "dirname")

DEFAULT_UNAME = (
    "#!/bin/sh\ncase \"$1\" in\n"
    f"  -m) echo x86_64 ;;\n  -r) echo {KERNEL_VER} ;;\n  *) echo Linux ;;\nesac\n"
)
DEFAULT_OS_RELEASE = (
    'NAME="Alibaba Cloud Linux"\nID="alinux"\n'
    'PRETTY_NAME="Alibaba Cloud Linux (alinux) 4.0"\nVERSION_ID="4.0"\n'
)


def _unpriv_kwargs() -> dict:
    if os.name == "nt" or pwd is None or os.geteuid() != 0:
        return {}
    try:
        pwd.getpwnam("nobody")
        return {"user": "nobody"}
    except KeyError:
        return {}


def _populate_build_dir(root: Path, mode: str) -> None:
    bd = root / "lib" / "modules" / KERNEL_VER / "build"
    bd.parent.mkdir(parents=True)
    if mode == "valid_symlink":
        target = root / "usr" / "src" / "kernels" / KERNEL_VER
        target.mkdir(parents=True)
        (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
        (target / "Module.symvers").write_text("", encoding="utf-8")
        bd.symlink_to(target, target_is_directory=True)
    elif mode == "dangling_symlink":
        bd.symlink_to(root / "usr" / "src" / "kernels" / KERNEL_VER)
    elif mode == "broken_makefile_symlink":
        bd.mkdir()
        (bd / "Makefile").symlink_to(root / "missing-makefile")
    elif mode == "unreadable_makefile":
        bd.mkdir()
        mk = bd / "Makefile"
        mk.write_text("# secret\n", encoding="utf-8")
        mk.chmod(0o000)
    elif mode == "unreadable_dir":
        bd.mkdir()
        (bd / "Makefile").write_text("# hidden\n", encoding="utf-8")
        bd.chmod(0o000)
    else:
        raise ValueError(f"unsupported build_dir_mode: {mode}")


def _restore_perms(root: Path) -> None:
    bd = root / "lib" / "modules" / KERNEL_VER / "build"
    if bd.exists():
        bd.chmod(0o755)
        mk = bd / "Makefile"
        if mk.exists():
            mk.chmod(0o644)


def _write_stubs(bindir: Path, defaults: dict[str, str], real_tools: tuple[str, ...], overrides, omit) -> None:
    stubs = dict(defaults)
    if overrides:
        stubs.update(overrides)
    for name in omit:
        stubs.pop(name, None)
    for name, body in stubs.items():
        p = bindir / name
        p.write_text(body, encoding="utf-8", newline="\n")
        p.chmod(0o755)
    for tool in real_tools:
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)


def _chmod_tree_traversable(root: Path, *extra: Path) -> None:
    root.chmod(0o755)
    for d in (root / "bin", root / "etc", root / "lib", root / "lib" / "modules", root / "lib" / "modules" / KERNEL_VER, *extra):
        if d.exists():
            d.chmod(0o755)


def build_verify_fixture(
    root: Path, *, os_release=None, build_dir_mode="valid_symlink",
    headers_mode="valid", stub_overrides=None, omit_stubs=(),
) -> tuple[Path, Path]:
    bindir = root / "bin"
    bindir.mkdir()
    plugin_dir = root / "gcc-plugin"
    plugin_dir.mkdir()
    defaults = {
        "uname": DEFAULT_UNAME,
        "rpm": '#!/bin/sh\necho "1.0.0"\nexit 0\n',
        "gcc": f'#!/bin/sh\n[ "$1" = "-print-file-name=plugin" ] && {{ echo "{plugin_dir}"; exit 0; }}\necho "gcc (GCC) 12.3.1"\n',
        "cc": "#!/bin/sh\nexit 0\n",
        "make": '#!/bin/sh\n[ "$1" = "--version" ] && { echo "GNU Make 4.3"; exit 0; }\n: > test_module.ko\nexit 0\n',
        "kmod": '#!/bin/sh\necho "kmod version 28"\n',
        "git": '#!/bin/sh\necho "git version 2.43.0"\n',
        "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
    }
    _write_stubs(bindir, defaults, VERIFY_REAL_TOOLS, stub_overrides, omit_stubs)
    (root / "etc").mkdir()
    (root / "etc" / "os-release").write_text(
        DEFAULT_OS_RELEASE if os_release is None else os_release, encoding="utf-8", newline="\n",
    )
    headers = root / "usr" / "include" / "linux"
    headers.mkdir(parents=True)
    if headers_mode == "valid":
        (headers / "version.h").write_text("#define LINUX_VERSION_CODE 0\n", encoding="utf-8")
    elif headers_mode == "broken_symlink_and_dir":
        (headers / "broken.h").symlink_to(root / "does-not-exist.h")
        fake_dir = headers / "fake.h"
        fake_dir.mkdir()
        (fake_dir / "nested.txt").write_text("x\n", encoding="utf-8")
    else:
        raise ValueError(f"unsupported headers_mode: {headers_mode}")
    _populate_build_dir(root, build_dir_mode)
    src = VERIFY_ENV_SH.read_text(encoding="utf-8")
    src = src.replace("/etc/os-release", str(root / "etc" / "os-release"))
    src = src.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    src = src.replace("/usr/include/linux", str(headers))
    script = root / "verify-env-under-test.sh"
    script.write_text(src, encoding="utf-8", newline="\n")
    script.chmod(0o755)
    return bindir, script


def run_verify(
    root: Path, bash: str, *, args=(), cwd=None, extra_env=None, unprivileged=False, **kw,
) -> subprocess.CompletedProcess[str]:
    bindir, script = build_verify_fixture(root, **kw)
    tmpdir = root / "tmp"
    tmpdir.mkdir(exist_ok=True)
    run_kw = _unpriv_kwargs() if unprivileged else {}
    if run_kw:
        _chmod_tree_traversable(root, root / "usr", root / "usr" / "include", root / "usr" / "include" / "linux")
        tmpdir.chmod(0o777)
    env = {"PATH": str(bindir), "HOME": str(root), "TMPDIR": str(tmpdir), "LC_ALL": "C", "TERM": "dumb"}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [bash, str(script), *args], cwd=str(cwd or root), env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, **run_kw,
    )


def run_install(
    root: Path, bash: str, *, args=(), os_release=None, build_dir_mode="valid_symlink",
    bypass_root=True, stub_overrides=None, omit_stubs=(), unprivileged=False,
) -> subprocess.CompletedProcess[str]:
    bindir = root / "bin"
    bindir.mkdir()
    _write_stubs(bindir, {"uname": DEFAULT_UNAME, "yum": "#!/bin/sh\nexit 0\n"}, INSTALL_REAL_TOOLS, stub_overrides, omit_stubs)
    (root / "etc").mkdir()
    (root / "etc" / "os-release").write_text(
        DEFAULT_OS_RELEASE if os_release is None else os_release, encoding="utf-8", newline="\n",
    )
    _populate_build_dir(root, build_dir_mode)
    shutil.copy(SCRIPTS_DIR / "packages.sh", root)
    src = INSTALL_DEPS_SH.read_text(encoding="utf-8")
    if bypass_root:
        src = src.replace('[ "$EUID" -ne 0 ]', "false")
    src = src.replace("/etc/os-release", str(root / "etc" / "os-release"))
    src = src.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    script = root / "install-deps-under-test.sh"
    script.write_text(src, encoding="utf-8", newline="\n")
    script.chmod(0o755)
    run_kw = _unpriv_kwargs() if unprivileged else {}
    if run_kw:
        _chmod_tree_traversable(root)
    env = {"PATH": str(bindir), "HOME": str(root), "TMPDIR": str(root), "LC_ALL": "C", "TERM": "dumb"}
    return subprocess.run(
        [bash, str(script), *args], cwd=str(root), env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, **run_kw,
    )


@unittest.skipIf(os.name == "nt", "POSIX shell script regression tests require Linux/macOS")
class TestVerifyEnvFailures(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        missing = [t for t in VERIFY_REAL_TOOLS if not shutil.which(t)]
        cls.bash = shutil.which("bash")
        if not VERIFY_ENV_SH.is_file() or missing or not cls.bash:
            raise unittest.SkipTest("verify-env.sh or host POSIX tools unavailable")

    def test_help_and_invalid_cli_args_have_no_side_effects(self) -> None:
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                marker = root / "make-ran"
                proc = run_verify(root, self.bash, args=(flag,), stub_overrides={"make": f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexit 1\n"})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Usage: ./verify-env.sh", proc.stdout)
                self.assertFalse(marker.exists())
        for bad_args in (("--unknown",), ("unexpected",), ("--", "extra")):
            with self.subTest(bad_args=bad_args), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                marker = root / "make-ran"
                proc = run_verify(root, self.bash, args=bad_args, stub_overrides={"make": f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexit 1\n"})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("Error:", proc.stderr)
                self.assertFalse(marker.exists())

    def test_os_release_handles_quoting_comments_and_missing_pretty_name(self) -> None:
        for label, content, expected, forbidden in (
            ("unquoted", "ID=alinux\nPRETTY_NAME=Alibaba Cloud Linux 4\n", "OS: Alibaba Cloud Linux 4", "PRETTY_NAME="),
            ("single_quoted", "ID=alinux\nPRETTY_NAME='Alinux 4 Custom'\n", "OS: Alinux 4 Custom", "'Alinux"),
            ("comment_ignored", '# PRETTY_NAME="Wrong"\nID=alinux\nPRETTY_NAME="Real Alinux 4"\n', "OS: Real Alinux 4", "Wrong"),
            ("missing_pretty_name", 'NAME="Alibaba Cloud Linux"\nID=alinux\n', "OS: Alibaba Cloud Linux", None),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                proc = run_verify(Path(tmp).resolve(), self.bash, os_release=content)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(expected, proc.stdout)
                if forbidden:
                    self.assertNotIn(forbidden, proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, os_release='# Note: not alinux\nID=ubuntu\nPRETTY_NAME="Ubuntu 22.04"\n')
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Not Alinux4 system", proc.stdout)
            self.assertNotIn("OS: Ubuntu", proc.stdout)
        for label, content in (
            ("token_in_version", 'ID=ubuntu\nPRETTY_NAME="Ubuntu 22.04 LTS"\nVERSION="22.04 (alinux-derived)"\n'),
            ("token_in_url", 'ID=ubuntu\nPRETTY_NAME="Ubuntu 22.04 LTS"\nHOME_URL="https://example.org/alinux/mirror"\n'),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                proc = run_verify(Path(tmp).resolve(), self.bash, os_release=content)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Not Alinux4 system", proc.stdout)
                self.assertNotIn("OS: Ubuntu", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, os_release='ID_LIKE="alinux"\nPRETTY_NAME="Alinux 4"\n')
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("OS: Alinux 4", proc.stdout)

    def test_uname_failure_and_unsafe_kernel_release_fail_cleanly(self) -> None:
        for label, stub in (
            ("uname_r_error", '#!/bin/sh\n[ "$1" = "-m" ] && { echo x86_64; exit 0; }\nexit 1\n'),
            ("uname_r_empty", '#!/bin/sh\n[ "$1" = "-m" ] && { echo x86_64; exit 0; }\necho ""\n'),
            ("uname_r_traversal", '#!/bin/sh\n[ "$1" = "-m" ] && { echo x86_64; exit 0; }\necho "../escape"\n'),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                proc = run_verify(Path(tmp).resolve(), self.bash, stub_overrides={"uname": stub})
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("Failed to detect valid running kernel version", proc.stdout)
                self.assertIn("Skipping test compilation", proc.stdout)
                self.assertNotIn("kernel-devel-../escape", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, stub_overrides={"uname": '#!/bin/sh\n[ "$1" = "-r" ] && { echo 6.6.1; exit 0; }\nexit 1\n'})
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Failed to detect host architecture", proc.stdout)

    def test_missing_rpm_and_empty_rpm_version_fail_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, omit_stubs=("rpm",))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("rpm command not found", proc.stdout)
            self.assertNotIn("gcc (missing)", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, stub_overrides={"rpm": '#!/bin/sh\necho "   "\nexit 0\n'})
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("rpm query returned empty version", proc.stdout)
            self.assertNotIn("gcc ()", proc.stdout)

    def test_gcc_plugin_relative_cwd_dir_and_broken_cc_and_blank_versions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "plugin").mkdir()
            proc = run_verify(
                root, self.bash, cwd=root,
                stub_overrides={
                    "gcc": '#!/bin/sh\n[ "$1" = "-print-file-name=plugin" ] && { echo plugin; exit 0; }\necho "gcc (GCC) 12.3.1"\n',
                    "cc": "#!/bin/sh\nexit 1\n",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("GCC plugins not found (optional)", proc.stdout)
            self.assertNotIn("GCC plugins available", proc.stdout)
            self.assertIn("CC linker probe failed", proc.stdout)
            self.assertNotIn("CC linker available", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(
                Path(tmp).resolve(), self.bash,
                stub_overrides={"kmod": '#!/bin/sh\nprintf "\\nkmod version 28\\n"\n', "git": '#!/bin/sh\necho "   "\n', "ccache": '#!/bin/sh\necho "   "\n'},
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("kmod --version failed", proc.stdout)
            self.assertIn("git --version failed (optional)", proc.stdout)
            self.assertIn("ccache --version failed (optional)", proc.stdout)

    def test_kernel_headers_reject_broken_symlink_and_directory_glob(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, headers_mode="broken_symlink_and_dir")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Kernel headers not found", proc.stdout)
            self.assertNotIn("Kernel headers installed", proc.stdout)

    def test_build_dir_broken_makefile_symlink_and_unreadable_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(Path(tmp).resolve(), self.bash, build_dir_mode="broken_makefile_symlink")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Kbuild Makefile symlink is broken", proc.stdout)
        if os.geteuid() == 0 and not _unpriv_kwargs():
            self.skipTest("cannot drop privileges to verify permission checks")
        for mode, expected in (("unreadable_makefile", "Kbuild Makefile is not readable"), ("unreadable_dir", "Build directory is not accessible")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                try:
                    proc = run_verify(root, self.bash, build_dir_mode=mode, unprivileged=True)
                finally:
                    _restore_perms(root)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(expected, proc.stdout)
                self.assertNotIn("Kbuild Makefile exists", proc.stdout)

    def test_compilation_cdpath_spaces_failure_log_and_sigterm_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "reltmp").mkdir()
            decoy = root / "decoy"
            (decoy / "reltmp").mkdir(parents=True)
            proc = run_verify(root, self.bash, cwd=root, extra_env={"TMPDIR": "reltmp", "CDPATH": str(decoy)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Test module compiled successfully", proc.stdout)
            self.assertEqual(list((decoy / "reltmp").iterdir()), [])
            self.assertEqual(list((root / "reltmp").iterdir()), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            spaced = root / "tmp with spaces"
            spaced.mkdir()
            rec = root / "recorded-makefile"
            proc = run_verify(
                root, self.bash, extra_env={"TMPDIR": str(spaced)},
                stub_overrides={"make": f'#!/bin/sh\n[ "$1" = "--version" ] && {{ echo "GNU Make 4.3"; exit 0; }}\ncat Makefile > {shlex.quote(str(rec))}\n: > test_module.ko\nexit 0\n'},
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('$(MAKE) -C "$(KERNEL_DIR)" M="$(CURDIR)" modules', rec.read_text(encoding="utf-8"))
            self.assertEqual(list(spaced.iterdir()), [])

        with tempfile.TemporaryDirectory() as tmp:
            proc = run_verify(
                Path(tmp).resolve(), self.bash,
                stub_overrides={"make": '#!/bin/sh\n[ "$1" = "--version" ] && { echo "GNU Make 4.3"; exit 0; }\necho "kbuild fatal: missing linux/init.h" >&2\nexit 2\n'},
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Test module compilation failed", proc.stdout)
            self.assertIn("kbuild fatal: missing linux/init.h", proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sig_tmp = root / "sigtmp"
            sig_tmp.mkdir()
            started = root / "make-started"
            sleep_bin = shutil.which("sleep")
            self.assertIsNotNone(sleep_bin)
            bindir, script = build_verify_fixture(
                root, stub_overrides={"make": f'#!/bin/sh\n[ "$1" = "--version" ] && {{ echo "GNU Make 4.3"; exit 0; }}\n: > {shlex.quote(str(started))}\nexec {shlex.quote(sleep_bin)} 30\n'},
            )
            env = {"PATH": str(bindir), "HOME": str(root), "TMPDIR": str(sig_tmp), "LC_ALL": "C", "TERM": "dumb"}
            child = subprocess.Popen([self.bash, str(script)], cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 10.0
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started.exists(), "make stub did not start in time")
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=10)
            self.assertEqual(list(sig_tmp.iterdir()), [])

    def test_compilation_subshell_uses_absolute_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "reltmp").mkdir()
            recorded = root / "compile-env.txt"
            make_stub = (
                "#!/bin/sh\n"
                '[ "$1" = "--version" ] && { echo "GNU Make 4.3"; exit 0; }\n'
                f"printf '%s\\n%s\\n' \"$PWD\" \"$TMPDIR\" > {shlex.quote(str(recorded))}\n"
                ": > test_module.ko\n"
                "exit 0\n"
            )
            proc = run_verify(
                root,
                self.bash,
                cwd=root,
                extra_env={"TMPDIR": "reltmp"},
                stub_overrides={"make": make_stub},
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            cwd, tmpdir = recorded.read_text(encoding="utf-8").splitlines()
            self.assertTrue(Path(tmpdir).is_absolute(), tmpdir)
            self.assertEqual(tmpdir, cwd)
            self.assertEqual(list((root / "reltmp").iterdir()), [])


@unittest.skipIf(os.name == "nt", "POSIX shell script regression tests require Linux/macOS")
class TestInstallDepsFailures(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not INSTALL_DEPS_SH.is_file() or not cls.bash:
            raise unittest.SkipTest("install-deps.sh or bash unavailable")

    def test_help_and_invalid_args_before_root_check(self) -> None:
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                marker = root / "yum-ran"
                proc = run_install(root, self.bash, args=(flag,), bypass_root=False, stub_overrides={"yum": f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexit 0\n"})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Usage: sudo ./install-deps.sh", proc.stdout)
                self.assertFalse(marker.exists())
        for bad_args in (("--dry-run",), ("extra",), ("--", "extra")):
            with self.subTest(bad_args=bad_args), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                marker = root / "yum-ran"
                proc = run_install(root, self.bash, args=bad_args, stub_overrides={"yum": f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexit 0\n"})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("Error:", proc.stderr)
                self.assertFalse(marker.exists())

    def test_invalid_uname_fails_before_invoking_pkg_manager(self) -> None:
        for label, stub in (
            ("uname_r_error", '#!/bin/sh\n[ "$1" = "-m" ] && { echo x86_64; exit 0; }\nexit 1\n'),
            ("uname_r_empty", '#!/bin/sh\n[ "$1" = "-m" ] && { echo x86_64; exit 0; }\necho ""\n'),
            ("uname_r_traversal", '#!/bin/sh\n[ "$1" = "-m" ] && { echo x86_64; exit 0; }\necho "../bad"\n'),
            ("uname_m_error", '#!/bin/sh\n[ "$1" = "-r" ] && { echo 6.6.1; exit 0; }\nexit 1\n'),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                marker = root / "yum-ran"
                proc = run_install(root, self.bash, stub_overrides={"uname": stub, "yum": f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexit 0\n"})
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("Error:", proc.stderr)
                self.assertFalse(marker.exists())

    def test_os_release_comment_does_not_suppress_non_alinux_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install(Path(tmp).resolve(), self.bash, os_release="# Not alinux\nID=ubuntu\n")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Not an Alinux4 system", proc.stdout)

    def test_dnf_fallback_missing_pkg_mgr_and_install_failure_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dnf_log = root / "dnf.log"
            proc = run_install(root, self.bash, omit_stubs=("yum",), stub_overrides={"dnf": f'#!/bin/sh\necho "$@" >> {shlex.quote(str(dnf_log))}\nexit 0\n'})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Installation Complete!", proc.stdout)
            calls = dnf_log.read_text(encoding="utf-8")
            self.assertIn("install -y gcc", calls)
            self.assertIn(f"kernel-devel-{KERNEL_VER}", calls)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install(Path(tmp).resolve(), self.bash, omit_stubs=("yum",))
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("no supported package manager found", proc.stderr)
            self.assertNotIn("Installing common dependencies", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install(Path(tmp).resolve(), self.bash, stub_overrides={"yum": "#!/bin/sh\nexit 42\n"})
            self.assertEqual(proc.returncode, 42, proc.stdout + proc.stderr)
            self.assertIn("failed to install common dependencies via yum", proc.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            count = root / "yum-count"
            proc = run_install(root, self.bash, stub_overrides={"yum": f'#!/bin/sh\n[ -f {shlex.quote(str(count))} ] && exit 23\n: > {shlex.quote(str(count))}\nexit 0\n'})
            self.assertEqual(proc.returncode, 23, proc.stdout + proc.stderr)
            self.assertIn("failed to install kernel development packages", proc.stderr)

    def test_build_dir_issue_messages_and_unreadable_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install(Path(tmp).resolve(), self.bash, build_dir_mode="dangling_symlink")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Kernel build directory symlink is broken:", proc.stdout)
            self.assertNotIn("The kernel build directory was not found:", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install(Path(tmp).resolve(), self.bash, build_dir_mode="broken_makefile_symlink")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("broken Kbuild Makefile symlink", proc.stdout)
            self.assertIn("Installation Incomplete", proc.stdout)
        if os.geteuid() == 0 and not _unpriv_kwargs():
            self.skipTest("cannot drop privileges to verify permission checks")
        for mode, expected in (("unreadable_makefile", "Kbuild Makefile is not readable"), ("unreadable_dir", "Kernel build directory is not accessible")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                try:
                    proc = run_install(root, self.bash, build_dir_mode=mode, unprivileged=True)
                finally:
                    _restore_perms(root)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(expected, proc.stdout)
                self.assertIn("Installation Incomplete", proc.stdout)
                self.assertNotIn("Installation Complete!", proc.stdout)


KERNEL_RELEASE_SCRIPT = (
    Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "setup.sh"
)


class KernelSetupReleaseEdgeTests(unittest.TestCase):
    """uname -r output is validated before it reaches paths or package names."""

    def run_release(self, release, raw=False):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            uname = bindir / "uname"
            uname.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"-m\" ]; then echo x86_64; "
                "elif [ \"$1\" = \"-r\" ]; then printf '%s' \"$FAKE_RELEASE\"; "
                "else echo unknown; fi\n",
                encoding="utf-8",
            )
            uname.chmod(0o755)
            env = os.environ.copy()
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            env["FAKE_RELEASE"] = release
            return subprocess.run(
                ["bash", str(KERNEL_RELEASE_SCRIPT)],
                env=env, cwd=tmp, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20,
            )

    def test_unsafe_releases_exit_before_the_banner(self):
        for release in ("../escape", "a/b", ".", "..", "-bad", "has space", "x;y", "$(id)"):
            with self.subTest(release=release):
                result = self.run_release(release)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("invalid running kernel version", result.stderr)
                self.assertNotIn("Step 1", result.stdout)
                self.assertNotIn(release, result.stdout)

    def test_newline_inside_release_is_rejected(self):
        result = self.run_release("6.6.0\n../evil")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("invalid running kernel version", result.stderr)

    def test_ordinary_release_strings_are_not_rejected(self):
        for release in ("6.6.102-5.2.an23.x86_64", "5.10.134-16.3.al8.aarch64", "6.1.0+deb12"):
            with self.subTest(release=release):
                result = self.run_release(release)
                self.assertNotIn("invalid running kernel version", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
