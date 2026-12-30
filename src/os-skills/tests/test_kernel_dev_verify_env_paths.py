#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for KERNEL_BUILD_DIR and TMPDIR path handling in verify-env.sh.

Drives verify-env.sh with real bash and real GNU make against a mock Kbuild
Makefile so relative build paths, Make/shell metacharacters, and newline
injections are verified end-to-end.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
VERIFY_ENV_SH = SCRIPTS_DIR / "verify-env.sh"
KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
REAL_TOOLS = (
    "cat",
    "cut",
    "dirname",
    "grep",
    "head",
    "ls",
    "make",
    "mktemp",
    "readlink",
    "rm",
    "touch",
    "wc",
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

MOCK_KBUILD_MAKEFILE = """\
KBUILD_EXTMOD := $(M)

.PHONY: modules clean

modules:
\t@printf '%s' "$$PWD" > "$$KBUILD_CURDIR_LOG"
\t@printf '%s' "$$M" > "$$KBUILD_M_LOG"
\t@printf 'fake-ko-payload\\n' > "$$M/test_module.ko"

clean:
\t@rm -f -- "$$M/test_module.ko"
"""


def _write_text(path: Path, body: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)


def _write_exec(path: Path, body: str) -> None:
    _write_text(path, body)
    path.chmod(0o755)


def _populate_mock_kbuild(build_dir: Path) -> None:
    build_dir.mkdir(parents=True, exist_ok=True)
    _write_text(build_dir / "Makefile", MOCK_KBUILD_MAKEFILE)
    _write_text(build_dir / "Module.symvers", "")


def _prepare_base_env(
    root: Path,
    *,
    tmpdir: Optional[Path] = None,
    kernel_build_dir: Optional[str] = None,
    extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], Path, Path]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    plugin_dir = root / "gcc-plugin"
    plugin_dir.mkdir(exist_ok=True)

    stubs = {
        "uname": (
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  -m) echo x86_64 ;;\n"
            f"  -r) echo {KERNEL_VER} ;;\n"
            "  *)  echo Linux ;;\n"
            "esac\n"
        ),
        "rpm": '#!/bin/sh\necho "1.0.0"\nexit 0\n',
        "gcc": (
            "#!/bin/sh\n"
            f'[ "$1" = "-print-file-name=plugin" ] && {{ echo "{plugin_dir}"; exit 0; }}\n'
            'echo "gcc (GCC) 12.3.1"\n'
        ),
        "cc": "#!/bin/sh\nexit 0\n",
        "kmod": '#!/bin/sh\necho "kmod version 28"\n',
        "git": '#!/bin/sh\necho "git version 2.43.0"\n',
        "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
    }
    for name, body in stubs.items():
        _write_exec(bindir / name, body)

    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        link = bindir / tool
        if real and not link.exists():
            os.symlink(real, link)

    os_release = root / "os-release"
    _write_text(
        os_release,
        'NAME="Alibaba Cloud Linux"\n'
        'ID="alinux"\n'
        'PRETTY_NAME="Alibaba Cloud Linux 4"\n'
        'VERSION_ID="4"\n',
    )

    headers = root / "headers"
    headers.mkdir(exist_ok=True)
    _write_text(headers / "version.h", "#define LINUX_VERSION_CODE 0\n")

    work_tmp = tmpdir if tmpdir is not None else (root / "tmp")
    work_tmp.mkdir(parents=True, exist_ok=True)

    curdir_log = root / "kbuild-curdir.log"
    m_log = root / "kbuild-m.log"

    env: Dict[str, str] = {
        "PATH": str(bindir),
        "HOME": str(root),
        "TMPDIR": str(work_tmp),
        "LC_ALL": "C",
        "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release),
        "KERNEL_HEADERS_DIR": str(headers),
        "KBUILD_CURDIR_LOG": str(curdir_log),
        "KBUILD_M_LOG": str(m_log),
    }
    if kernel_build_dir is not None:
        env["KERNEL_BUILD_DIR"] = kernel_build_dir
    if extra_env:
        env.update(extra_env)

    return env, curdir_log, m_log


def _run_verify(
    bash: str,
    script: Path,
    cwd: Path,
    env: Dict[str, str],
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [bash, str(script)],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _gnu_make_at_least_4() -> bool:
    make_bin = shutil.which("make")
    if not make_bin:
        return False
    proc = subprocess.run(
        [make_bin, "--version"],
        env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        return False
    first = proc.stdout.splitlines()[0] if proc.stdout else ""
    match = re.match(r"^(?:GNU )?Make\s+(\d+)", first)
    return bool(match and int(match.group(1)) >= 4)


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash"),
    "requires POSIX bash",
)
class TestKernelDevVerifyEnvPaths(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not VERIFY_ENV_SH.is_file():
            raise unittest.SkipTest(f"missing script: {VERIFY_ENV_SH}")
        missing = [tool for tool in REAL_TOOLS if not shutil.which(tool)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")
        if not _gnu_make_at_least_4():
            raise unittest.SkipTest("requires GNU Make >= 4.0")
        cls.bash = shutil.which("bash") or "bash"

    def test_relative_kernel_build_dir_succeeds_in_step4_and_step8(self) -> None:
        cases = (
            ("dot_slash", "./fake-build", "fake-build", False),
            ("bare_relative_with_cdpath", "fake-build", "fake-build", True),
            ("leading_dash", "-fake-build", "-fake-build", False),
            ("single_dash", "-", "-", False),
        )
        for label, rel_value, dir_name, use_cdpath in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                caller_cwd = root / "caller"
                caller_cwd.mkdir()
                build_dir = caller_cwd / dir_name
                _populate_mock_kbuild(build_dir)

                extra_env: Dict[str, str] = {}
                if use_cdpath:
                    decoy = root / "decoy"
                    decoy_build = decoy / dir_name
                    decoy_build.mkdir(parents=True)
                    _write_text(decoy_build / "Makefile", "modules:\n\t@exit 99\n")
                    extra_env["CDPATH"] = str(decoy)

                tmpdir = root / "tmp"
                env, curdir_log, m_log = _prepare_base_env(
                    root,
                    tmpdir=tmpdir,
                    kernel_build_dir=rel_value,
                    extra_env=extra_env,
                )
                proc = _run_verify(self.bash, VERIFY_ENV_SH, caller_cwd, env)
                plain = ANSI_RE.sub("", proc.stdout)

                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Build directory exists:", plain)
                self.assertIn("Kbuild Makefile exists", plain)
                self.assertIn("Test module compiled successfully", plain)
                self.assertTrue(curdir_log.is_file(), "mock Kbuild did not run")
                self.assertEqual(
                    curdir_log.read_text(encoding="utf-8"),
                    str(build_dir),
                )
                got_m = m_log.read_text(encoding="utf-8")
                self.assertTrue(
                    got_m.startswith(str(tmpdir) + os.sep),
                    f"expected M under {tmpdir}, got {got_m!r}",
                )
                self.assertEqual(list(tmpdir.iterdir()), [])

    def test_symlink_parent_builds_in_the_tree_checked_in_step4(self) -> None:
        for absolute in (False, True):
            with self.subTest(absolute=absolute), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                caller = root / "caller"
                target = root / "releases" / "current"
                target.mkdir(parents=True)
                expected = target.parent / "build"
                _populate_mock_kbuild(expected)
                # Both trees can build. An exit-code check alone would miss the mix-up.
                _populate_mock_kbuild(caller / "build")
                (caller / "active").symlink_to(target, target_is_directory=True)
                override = Path("active/../build")
                if absolute:
                    override = caller / override
                env, curdir_log, _ = _prepare_base_env(root, kernel_build_dir=str(override))

                proc = _run_verify(self.bash, VERIFY_ENV_SH, caller, env)

                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"Build directory exists: {expected}", proc.stdout)
                self.assertEqual(curdir_log.read_text(encoding="utf-8"), str(expected))

    def test_kernel_build_dir_injection_payloads_stay_literal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cases = (
                ("make_shell", lambda s: f"k$(shell touch {s})end", False),
                ("hash_comment", lambda s: "k#comment", False),
                ("backtick", lambda s: f"k`touch {s}`end", False),
                ("cmd_subst", lambda s: f"k$(touch {s})end", False),
                ("double_quote", lambda s: 'k"quote"end', False),
                ("spaces", lambda s: "k with spaces", False),
                ("relative_make_shell", lambda s: f"rel $(shell touch {s}) #dir", True),
            )
            for label, make_name, is_relative in cases:
                with self.subTest(case=label):
                    root = base / label
                    root.mkdir()
                    sentinel = root / "SENTINEL_PWNED"
                    rel_name = make_name(sentinel)
                    caller_cwd = root / "work"
                    caller_cwd.mkdir()
                    build_dir = caller_cwd / rel_name
                    _populate_mock_kbuild(build_dir)

                    tmpdir = root / "tmp"
                    kbuild_env = f"./{rel_name}" if is_relative else str(build_dir)
                    env, curdir_log, m_log = _prepare_base_env(
                        root,
                        tmpdir=tmpdir,
                        kernel_build_dir=kbuild_env,
                    )
                    proc = _run_verify(self.bash, VERIFY_ENV_SH, caller_cwd, env)
                    plain = ANSI_RE.sub("", proc.stdout)

                    self.assertFalse(
                        sentinel.exists(),
                        f"injection executed for KERNEL_BUILD_DIR case={label}: {sentinel}",
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("Test module compiled successfully", plain)
                    self.assertTrue(curdir_log.is_file(), "mock Kbuild did not run")
                    self.assertEqual(
                        curdir_log.read_text(encoding="utf-8"),
                        str(build_dir),
                    )
                    got_m = m_log.read_text(encoding="utf-8")
                    self.assertTrue(
                        got_m.startswith(str(tmpdir) + os.sep),
                        f"expected M under {tmpdir}, got {got_m!r}",
                    )

    def test_tmpdir_injection_payloads_pass_m_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cases = (
                ("cmd_subst", lambda s: f"t$(touch {s})end"),
                ("make_shell", lambda s: f"t$(shell touch {s})end"),
                ("backtick", lambda s: f"t`touch {s}`end"),
                ("hash", lambda s: "t#comment"),
                ("spaces", lambda s: "t with spaces"),
                ("double_quote", lambda s: 't"quote"end'),
            )
            for label, make_name in cases:
                with self.subTest(case=label):
                    root = base / label
                    root.mkdir()
                    sentinel = root / "SENTINEL_PWNED"
                    build_dir = root / "kbuild"
                    _populate_mock_kbuild(build_dir)

                    tmpdir = root / "tmpbase" / make_name(sentinel)
                    tmpdir.mkdir(parents=True)

                    env, curdir_log, m_log = _prepare_base_env(
                        root,
                        tmpdir=tmpdir,
                        kernel_build_dir=str(build_dir),
                    )
                    proc = _run_verify(self.bash, VERIFY_ENV_SH, root, env)
                    plain = ANSI_RE.sub("", proc.stdout)

                    self.assertFalse(
                        sentinel.exists(),
                        f"injection executed for TMPDIR case={label}: {sentinel}",
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("Test module compiled successfully", plain)
                    self.assertTrue(curdir_log.is_file(), "mock Kbuild did not run")
                    self.assertEqual(
                        curdir_log.read_text(encoding="utf-8"),
                        str(build_dir),
                    )
                    got_m = m_log.read_text(encoding="utf-8")
                    self.assertTrue(
                        got_m.startswith(str(tmpdir) + os.sep),
                        f"expected verbatim M under {tmpdir!r}, got {got_m!r}",
                    )
                    self.assertEqual(list(tmpdir.iterdir()), [])

    def test_newline_in_kernel_build_dir_fails_in_step4_and_skips_make(self) -> None:
        cases = ("injected_make_rule", "existing_newline_dir", "symlink_to_trailing_newline")
        for label in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                sentinel = root / "SENTINEL_PWNED"
                make_ran = root / "make-invoked-for-build"

                if label == "injected_make_rule":
                    bad_build_dir = (
                        f"{root / 'kbuild'}\n"
                        ".DEFAULT_GOAL := pwn\n"
                        "pwn:\n"
                        f"\ttouch {sentinel}\n"
                    )
                elif label == "symlink_to_trailing_newline":
                    # The name without the final newline is also a valid, different tree.
                    _populate_mock_kbuild(root / "build")
                    _populate_mock_kbuild(root / "build\n")
                    (root / "active").symlink_to(root / "build\n", target_is_directory=True)
                    bad_build_dir = str(root / "active")
                else:
                    nl_dir = root / "line1\nline2"
                    _populate_mock_kbuild(nl_dir)
                    bad_build_dir = str(nl_dir)

                env, curdir_log, m_log = _prepare_base_env(
                    root,
                    kernel_build_dir=bad_build_dir,
                )
                # Wrap real make so Step 6 (--version) works while any Step 8 invocation is caught.
                real_make = shutil.which("make")
                assert real_make is not None
                make_wrapper = root / "bin" / "make"
                make_wrapper.unlink()
                _write_exec(
                    make_wrapper,
                    "#!/bin/sh\n"
                    'if [ "$1" = "--version" ]; then\n'
                    f'  exec "{real_make}" "$@"\n'
                    "fi\n"
                    f': > "{make_ran}"\n'
                    f'exec "{real_make}" "$@"\n',
                )

                proc = _run_verify(self.bash, VERIFY_ENV_SH, root, env)
                plain = ANSI_RE.sub("", proc.stdout)

                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertFalse(
                    sentinel.exists(),
                    f"newline injection executed for case={label}",
                )
                self.assertFalse(
                    make_ran.exists(),
                    f"Step 8 should not invoke make for newline KERNEL_BUILD_DIR ({label})",
                )
                self.assertFalse(curdir_log.exists())
                self.assertFalse(m_log.exists())
                self.assertIn("newline", plain.lower())
                self.assertIn("Skipping test compilation", plain)
                self.assertNotIn("Build directory exists:", plain)
                self.assertNotIn("Test module compiled successfully", plain)

    def test_normal_absolute_and_default_build_dir_succeed(self) -> None:
        with self.subTest(mode="absolute_override"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build_dir = root / "kbuild"
            _populate_mock_kbuild(build_dir)
            tmpdir = root / "tmp"
            env, curdir_log, m_log = _prepare_base_env(
                root,
                tmpdir=tmpdir,
                kernel_build_dir=str(build_dir),
            )
            proc = _run_verify(self.bash, VERIFY_ENV_SH, root, env)
            plain = ANSI_RE.sub("", proc.stdout)

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Build directory exists:", plain)
            self.assertIn("Kbuild Makefile exists", plain)
            self.assertIn("Test module compiled successfully", plain)
            self.assertEqual(curdir_log.read_text(encoding="utf-8"), str(build_dir))
            self.assertTrue(m_log.read_text(encoding="utf-8").startswith(str(tmpdir) + os.sep))

        with self.subTest(mode="default_lib_modules"), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real_target = root / "usr" / "src" / "kernels" / KERNEL_VER
            _populate_mock_kbuild(real_target)
            default_build = root / "lib" / "modules" / KERNEL_VER / "build"
            default_build.parent.mkdir(parents=True)
            default_build.symlink_to(real_target, target_is_directory=True)

            script = root / "verify-env-under-test.sh"
            source = VERIFY_ENV_SH.read_text(encoding="utf-8").replace(
                "/lib/modules/", str(root / "lib" / "modules") + os.sep
            )
            _write_exec(script, source)
            shutil.copy(SCRIPTS_DIR / "packages.sh", root / "packages.sh")

            tmpdir = root / "tmp"
            env, curdir_log, m_log = _prepare_base_env(
                root,
                tmpdir=tmpdir,
                kernel_build_dir=None,
            )
            proc = _run_verify(self.bash, script, root, env)
            plain = ANSI_RE.sub("", proc.stdout)

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Build directory exists:", plain)
            self.assertIn("Test module compiled successfully", plain)
            self.assertEqual(
                Path(curdir_log.read_text(encoding="utf-8")).resolve(),
                real_target,
            )
            self.assertTrue(m_log.read_text(encoding="utf-8").startswith(str(tmpdir) + os.sep))


if __name__ == "__main__":
    unittest.main(verbosity=2)
