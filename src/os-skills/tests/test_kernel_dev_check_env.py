"""Regression tests for check-env.sh kernel build directory validation."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "check-env.sh"
)

KERNEL_VER = "9.9.9-fake"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _unpriv_kwargs() -> dict:
    if os.name == "nt" or pwd is None:
        return {}
    if os.geteuid() != 0:
        return {}
    try:
        pwd.getpwnam("nobody")
        return {"user": "nobody"}
    except KeyError:
        return {}


def _restore_tree_perms(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o755)
        for name in dirnames:
            p = os.path.join(dirpath, name)
            if not os.path.islink(p):
                os.chmod(p, 0o755)
        for name in filenames:
            p = os.path.join(dirpath, name)
            if not os.path.islink(p):
                os.chmod(p, 0o644)


class TestCheckEnvBuildDir(unittest.TestCase):
    def _run_check_env(
        self,
        setup_build_entry,
        *,
        unprivileged: bool = False,
        missing: str | tuple[str, ...] | None = None,
        gcc_body: str | None = None,
        rpm_body: str | None = None,
        kernel_build_dir: str | None = None,
        manager: str = "rpm",
        with_gcc: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        run_kwargs: dict = {}
        if unprivileged:
            if os.name == "nt":
                self.skipTest("POSIX permission bits required")
            run_kwargs = _unpriv_kwargs()
            if os.geteuid() == 0 and not run_kwargs:
                self.skipTest("unprivileged test requires non-root user or nobody")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_bin.chmod(0o755)

            _write_exe(
                fake_bin / "uname",
                f"#!/bin/sh\ncase \"$1\" in\n-m) echo x86_64 ;;\n-r) echo {KERNEL_VER} ;;\nesac\n",
            )
            missing_names: tuple[str, ...] = ()
            if missing is not None:
                missing_names = (missing,) if isinstance(missing, str) else tuple(missing)
            if manager == "apt-get":
                checks = "".join(
                    f'[ "$3" = "{name}" ] && exit 1\n' for name in missing_names
                )
                _write_exe(
                    fake_bin / "dpkg-query",
                    "#!/bin/sh\n" + checks + "echo 'amd64 ok installed'\nexit 0\n",
                )
                _write_exe(fake_bin / "dpkg", "#!/bin/sh\necho amd64\nexit 0\n")
                _write_exe(fake_bin / "apt-get", "#!/bin/sh\nexit 0\n")
            else:
                rpm_body = rpm_body or "#!/bin/sh\necho 1.0.0\nexit 0\n"
                if missing_names:
                    checks = "".join(
                        f'[ "$2" = "{name}" ] && exit 1\n' for name in missing_names
                    )
                    rpm_body = "#!/bin/sh\n" + checks + "echo 1.0.0\nexit 0\n"
                _write_exe(fake_bin / "rpm", rpm_body)
            if with_gcc:
                _write_exe(
                    fake_bin / "gcc",
                    gcc_body or "#!/bin/sh\necho 'gcc (fake) 12.0'\n",
                )

            mod_dir = root / "lib" / "modules" / KERNEL_VER
            mod_dir.mkdir(parents=True)
            for parent in (root / "lib", root / "lib" / "modules", mod_dir):
                parent.chmod(0o755)
            build_path = mod_dir / "build"
            setup_build_entry(root, build_path)

            patched_script = root / "check-env.sh"
            text = SCRIPT.read_text(encoding="utf-8").replace(
                'BUILD_DIR="/lib/modules/$KERNEL_VER/build"',
                f'BUILD_DIR="{root}/lib/modules/$KERNEL_VER/build"',
            )
            _write_exe(patched_script, text)

            env = os.environ.copy()
            env["LC_ALL"] = "C"
            shutil.copy(SCRIPT.with_name("packages.sh"), root)
            (root / "packages.sh").chmod(0o644)
            for tool in ("bash", "dirname", "grep", "cut", "head", "readlink"):
                (fake_bin / tool).symlink_to(shutil.which(tool))
            env["PATH"] = str(fake_bin)
            if kernel_build_dir is not None:
                env["KERNEL_BUILD_DIR"] = kernel_build_dir
            bash = shutil.which("bash") or "bash"
            try:
                return subprocess.run(
                    [bash, str(patched_script)],
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=str(root),
                    **run_kwargs,
                )
            finally:
                _restore_tree_perms(root)

    def test_valid_directory_succeeds(self) -> None:
        def setup(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_valid_symlink_to_directory_succeeds(self) -> None:
        def setup(root: Path, build: Path) -> None:
            target = root / "kernel-src"
            target.mkdir()
            (target / "Makefile").write_text("all:\n", encoding="utf-8")
            build.symlink_to(target)

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_directory_without_makefile_fails_as_incomplete(self) -> None:
        proc = self._run_check_env(lambda _root, build: build.mkdir())
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("missing Makefile", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_dangling_symlink_fails_and_suggests_kernel_devel(self) -> None:
        proc = self._run_check_env(
            lambda root, build: build.symlink_to(root / "missing-kernel-src")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_symlink_to_file_fails_and_suggests_kernel_devel(self) -> None:
        def setup(root: Path, build: Path) -> None:
            target = root / "not-a-dir"
            target.write_text("file\n", encoding="utf-8")
            build.symlink_to(target)

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_regular_file_fails_and_suggests_kernel_devel(self) -> None:
        proc = self._run_check_env(lambda _root, build: build.write_text("x", encoding="utf-8"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("(not a directory)", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_broken_makefile_symlink_fails(self) -> None:
        def setup(root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").symlink_to(root / "missing-makefile")

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("(broken Makefile symlink)", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_unreadable_makefile_fails(self) -> None:
        def setup(_root: Path, build: Path) -> None:
            build.mkdir()
            mk = build / "Makefile"
            mk.write_text("all:\n", encoding="utf-8")
            mk.chmod(0o000)

        proc = self._run_check_env(setup, unprivileged=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("(Makefile is not readable)", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_inaccessible_build_dir_modes_fail(self) -> None:
        for mode in (0o111, 0o444, 0o000):
            with self.subTest(mode=oct(mode)):
                def setup(_root: Path, build: Path, dir_mode: int = mode) -> None:
                    build.mkdir()
                    (build / "Makefile").write_text("all:\n", encoding="utf-8")
                    build.chmod(dir_mode)

                proc = self._run_check_env(setup, unprivileged=True)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("(not accessible)", proc.stdout)
                self.assertNotIn("missing Makefile", proc.stdout)
                self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_symlink_to_unreadable_build_dir_fails(self) -> None:
        def setup(root: Path, build: Path) -> None:
            target = root / "kernel-src"
            target.mkdir()
            (target / "Makefile").write_text("all:\n", encoding="utf-8")
            target.chmod(0o111)
            build.symlink_to(target)

        proc = self._run_check_env(setup, unprivileged=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("(not accessible)", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_missing_build_dir_fails_with_not_found(self) -> None:
        proc = self._run_check_env(lambda _root, _build: None)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("(not found)", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_missing_common_only_package_fails(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        for missing in ("git", "dwarves", "wget", "curl"):
            with self.subTest(missing=missing):
                proc = self._run_check_env(valid_build, missing=missing)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"{missing} (missing)", proc.stdout)
                self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_missing_ccache_does_not_fail_on_rpm_systems(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build, missing="ccache")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed!", proc.stdout)
        self.assertNotIn("ccache", proc.stdout)

    def test_missing_ccache_fails_on_apt_systems(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build, missing="ccache", manager="apt-get")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("ccache (missing)", proc.stdout)
        self.assertIn("sudo apt-get install -y ccache", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    @staticmethod
    def _install_lines(output: str) -> list[str]:
        return [
            line.strip()
            for line in output.splitlines()
            if line.strip().startswith("sudo ")
        ]

    def test_missing_kernel_devel_and_build_dir_lists_package_once(self) -> None:
        proc = self._run_check_env(
            lambda _root, _build: None, missing=f"kernel-devel-{KERNEL_VER}"
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [f"sudo yum install -y kernel-devel-{KERNEL_VER}"],
            output,
        )
        self.assertIn("the build directory", proc.stdout)
        self.assertIn(
            f"(created by installing kernel-devel-{KERNEL_VER})", proc.stdout
        )

    def test_installed_kernel_devel_with_missing_build_dir_suggests_package_once(self) -> None:
        proc = self._run_check_env(lambda _root, _build: None)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [f"sudo yum install -y kernel-devel-{KERNEL_VER}"],
            output,
        )

    def test_missing_kernel_devel_with_existing_build_dir_lists_package_once(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build, missing=f"kernel-devel-{KERNEL_VER}")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [f"sudo yum install -y kernel-devel-{KERNEL_VER}"],
            output,
        )

    def test_missing_other_package_and_build_dir_keep_separate_commands(self) -> None:
        proc = self._run_check_env(lambda _root, _build: None, missing="gcc")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [
                "sudo yum install -y gcc",
                f"sudo yum install -y kernel-devel-{KERNEL_VER}",
            ],
            output,
        )

    def test_missing_kernel_devel_and_other_package_lists_each_once(self) -> None:
        proc = self._run_check_env(
            lambda _root, _build: None,
            missing=("gcc", f"kernel-devel-{KERNEL_VER}"),
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [f"sudo yum install -y gcc kernel-devel-{KERNEL_VER}"],
            output,
        )

    def test_healthy_host_has_no_install_hint(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("All dependencies are installed!", proc.stdout)
        self.assertEqual(self._install_lines(proc.stdout), [], output)

    def test_failing_gcc_version_probe_fails_check(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(
            valid_build,
            gcc_body="#!/bin/sh\necho 'gcc (fake) 12.0'\nexit 126\n",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("gcc --version failed", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)
        self.assertNotIn("You can now compile kernel modules.", proc.stdout)

    def test_whitespace_gcc_version_output_fails_check(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build, gcc_body="#!/bin/sh\nprintf '   \\n'\n")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("gcc --version failed", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)
        self.assertNotIn("You can now compile kernel modules.", proc.stdout)

    def test_compiler_minimum_matches_verify_env(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        for banner, expected in (
            ("gcc (Ubuntu 9.5.0-1ubuntu1~22.04) 9.5.0", 1),
            ("unknown compiler 14.0", 1),
            ("aarch64-linux-gnu-gcc-10 (Debian 10.2.1-6) 10.2.1", 0),
        ):
            with self.subTest(banner=banner):
                proc = self._run_check_env(
                    valid_build, gcc_body=f"#!/bin/sh\necho '{banner}'\n",
                )
                self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
                if expected:
                    self.assertIn("GCC >= 10.0 required", proc.stdout)
                    self.assertNotIn("gcc --version failed", proc.stdout)
                    self.assertNotIn("You can now compile kernel modules.", proc.stdout)
                else:
                    self.assertIn("All dependencies are installed!", proc.stdout)

    def test_healthy_gcc_version_probe_still_passes(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("gcc (fake) 12.0", proc.stdout)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_gcc_version_backslash_escapes_are_printed_literally(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(
            valid_build,
            gcc_body=(
                "#!/bin/sh\n"
                "printf '%s\\n' 'gcc (GCC) 12.3.1 \\033[31mred\\033[0m'\n"
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(r"gcc (GCC) 12.3.1 \033[31mred\033[0m", proc.stdout)
        self.assertNotIn("\x1b[31m", proc.stdout)

    def test_package_version_backslash_escapes_are_printed_literally(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(
            valid_build,
            rpm_body=(
                "#!/bin/sh\n"
                "printf '%s\\n' '1.0.0 \\033[31mred\\033[0m'\n"
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(r"gcc (1.0.0 \033[31mred\033[0m)", proc.stdout)
        self.assertNotIn("\x1b[31m", proc.stdout)

    def test_option_like_kernel_build_dir_resolves_as_a_path(self) -> None:
        seen: dict = {}

        def setup(root: Path, _build: Path) -> None:
            build = root / "--help"
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")
            seen["root"] = root

        proc = self._run_check_env(setup, kernel_build_dir="--help")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"--help -> {seen['root']}/--help", proc.stdout)
        self.assertNotIn("Usage: readlink", proc.stdout)

    def test_newline_kernel_build_dir_is_rejected(self) -> None:
        def setup(root: Path, _build: Path) -> None:
            build = root / "bad\nbuild"
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(setup, kernel_build_dir="bad\nbuild")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "must not contain newlines or control characters", proc.stdout
        )
        self.assertNotIn("bad\nbuild", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_c1_control_kernel_build_dir_is_rejected(self) -> None:
        proc = self._run_check_env(
            lambda _root, _build: None, kernel_build_dir="missing\u009b[31m"
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "must not contain newlines or control characters", proc.stdout
        )
        self.assertNotIn("missing\u009b", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    @unittest.skipIf(os.name == "nt", "raw byte environment values are POSIX-only")
    def test_raw_c1_and_invalid_utf8_kernel_build_dirs_are_rejected(self) -> None:
        for raw in (os.fsdecode(b"missing\x9b[31m"), os.fsdecode(b"missing\xff[31m")):
            with self.subTest(raw=raw):
                proc = self._run_check_env(
                    lambda _root, _build: None, kernel_build_dir=raw
                )
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(
                    "must not contain newlines or control characters", proc.stdout
                )
                self.assertNotIn(raw, proc.stdout)
                self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_valid_utf8_kernel_build_dir_proceeds(self) -> None:
        seen: dict = {}

        def setup(root: Path, _build: Path) -> None:
            build = root / "build-\u00e9"
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")
            seen["root"] = root

        proc = self._run_check_env(setup, kernel_build_dir="build-\u00e9")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            f"build-\u00e9 -> {seen['root']}/build-\u00e9", proc.stdout
        )
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_backslash_kernel_build_dir_is_printed_literally(self) -> None:
        seen: dict = {}

        def setup(root: Path, _build: Path) -> None:
            build = root / r"build\ndir"
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")
            seen["root"] = root

        proc = self._run_check_env(setup, kernel_build_dir=r"build\ndir")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"build\\ndir -> {seen['root']}/build\\ndir", proc.stdout)

    def test_missing_gcc_binary_fails_check(self) -> None:
        def valid_build(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(valid_build, with_gcc=False)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("gcc not found", proc.stdout)
        self.assertIn("- gcc not found", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)
        self.assertNotIn("You can now compile kernel modules.", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
