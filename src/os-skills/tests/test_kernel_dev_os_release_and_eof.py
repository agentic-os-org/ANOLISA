import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
)


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _make_stub_env(tmp: Path, *, os_release_text: str) -> dict:
    fake_bin = tmp / "bin"
    fake_bin.mkdir(exist_ok=True)
    os_rel = tmp / "os-release"
    os_rel.write_text(os_release_text, encoding="utf-8")
    _write_exec(fake_bin / "uname", '#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo 6.6.102-test\n')
    _write_exec(fake_bin / "apt-get", "#!/bin/sh\nexit 0\n")
    _write_exec(fake_bin / "yum", "#!/bin/sh\nexit 0\n")
    _write_exec(fake_bin / "dnf", "#!/bin/sh\nexit 0\n")
    _write_exec(fake_bin / "sudo", '#!/bin/sh\nexec "$@"\n')
    _write_exec(fake_bin / "rpm", '#!/bin/sh\n[ "$1" = "-q" ] && echo "1.0" && exit 0\nexit 0\n')
    _write_exec(fake_bin / "gcc", '#!/bin/sh\necho "gcc (Alinux) 12.2.1"\n')
    _write_exec(fake_bin / "make", '#!/bin/sh\necho "GNU Make 4.3"\n')
    _write_exec(fake_bin / "kmod", '#!/bin/sh\necho "kmod version 30"\n')
    return {
        **os.environ,
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "LC_ALL": "C",
    }


def _rewrite_script_os_release(src: Path, dst: Path, fake_os_rel: Path) -> None:
    text = src.read_text(encoding="utf-8").replace("/etc/os-release", str(fake_os_rel))
    dst.write_text(text, encoding="utf-8")
    dst.chmod(0o755)
    shutil.copy(src.with_name("packages.sh"), dst.parent)


class KernelDevOsReleaseAndEofTests(unittest.TestCase):
    def test_setup_handles_alinux_without_pretty_name_under_set_e(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(root, os_release_text="ID=alinux\nVERSION_ID=4\n")
            script = root / "setup.sh"
            _rewrite_script_os_release(SCRIPTS_DIR / "setup.sh", script, root / "os-release")
            res = subprocess.run(
                ["bash", str(script)],
                env=env,
                input="",
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertIn("Alinux4", res.stdout)
            self.assertIn("Step 3: Privilege Check", res.stdout)

    def test_setup_reports_eof_clearly_on_non_alinux_non_interactive_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(root, os_release_text='ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04"\n')
            script = root / "setup.sh"
            _rewrite_script_os_release(SCRIPTS_DIR / "setup.sh", script, root / "os-release")
            res = subprocess.run(
                ["bash", str(script)],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("Aborted: non-interactive input or EOF.", res.stderr)

    def test_setup_interactive_yes_and_no_remain_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(root, os_release_text='ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04"\n')
            script = root / "setup.sh"
            _rewrite_script_os_release(SCRIPTS_DIR / "setup.sh", script, root / "os-release")
            res_n = subprocess.run(
                ["bash", str(script)], env=env, input="n\n", capture_output=True, text=True, check=False
            )
            self.assertEqual(res_n.returncode, 1)
            self.assertNotIn("Aborted: non-interactive input or EOF.", res_n.stderr)

            res_y = subprocess.run(
                ["bash", str(script)], env=env, input="y\n", capture_output=True, text=True, check=False
            )
            self.assertIn("Step 3: Privilege Check", res_y.stdout)

    def test_non_identity_os_release_fields_do_not_make_the_host_alinux4(self) -> None:
        """A mirror URL or a VERSION mentioning alinux must not flip the verdict."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(
                root,
                os_release_text=(
                    'ID=ubuntu\nPRETTY_NAME="Ubuntu 22.04 LTS"\n'
                    'VERSION="22.04 (alinux-derived)"\n'
                    'HOME_URL="https://example.org/alinux/mirror"\n'
                ),
            )
            shutil.copy(SCRIPTS_DIR / "packages.sh", root)
            chk = root / "check-env.sh"
            ver = root / "verify-env.sh"
            _rewrite_script_os_release(SCRIPTS_DIR / "check-env.sh", chk, root / "os-release")
            _rewrite_script_os_release(SCRIPTS_DIR / "verify-env.sh", ver, root / "os-release")

            for tool in ("bash", "dirname", "grep", "head", "cut"):
                (root / "bin" / tool).symlink_to(shutil.which(tool))
            r_chk = subprocess.run(
                ["bash", str(chk)], env={**env, "PATH": str(root / "bin")},
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertIn("Not Alinux4 system", r_chk.stdout)
            self.assertNotIn("Alinux4", r_chk.stdout.replace("Not Alinux4 system", ""))

            r_ver = subprocess.run(
                ["bash", str(ver)], env=env, capture_output=True, text=True, encoding="utf-8", check=False
            )
            self.assertIn("Not Alinux4 system", r_ver.stdout)
            self.assertNotIn("OS: ", r_ver.stdout)

    def test_setup_and_install_deps_ignore_non_identity_os_release_fields(self) -> None:
        """setup.sh and install-deps.sh must ignore comments and non-identity os-release fields."""
        non_identity = (
            '# Reference: alinux mirror\n'
            'ID=ubuntu\nPRETTY_NAME="Ubuntu 22.04 LTS"\n'
            'VERSION="22.04 (alinux-derived)"\n'
            'HOME_URL="https://example.org/alinux/mirror"\n'
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(root, os_release_text=non_identity)
            setup = root / "setup.sh"
            _rewrite_script_os_release(SCRIPTS_DIR / "setup.sh", setup, root / "os-release")
            r_setup = subprocess.run(
                ["bash", str(setup)],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_setup.returncode, 1)
            self.assertIn("Not Alinux4 system", r_setup.stdout)
            self.assertIn("Aborted: non-interactive input or EOF.", r_setup.stderr)
            self.assertNotIn("Step 3: Privilege Check", r_setup.stdout)

            shutil.copy(SCRIPTS_DIR / "packages.sh", root)
            build_dir = root / "lib" / "modules" / "6.6.102-test" / "build"
            build_dir.mkdir(parents=True)
            (build_dir / "Makefile").write_text("all:\n", encoding="utf-8")
            inst = root / "install-deps.sh"
            inst_src = (
                (SCRIPTS_DIR / "install-deps.sh")
                .read_text(encoding="utf-8")
                .replace('[ "$EUID" -ne 0 ]', "false")
                .replace("/etc/os-release", str(root / "os-release"))
                .replace("/lib/modules/", str(root / "lib" / "modules") + "/")
            )
            inst.write_text(inst_src, encoding="utf-8")
            inst.chmod(0o755)
            for tool in ("bash", "dirname", "grep"):
                (root / "bin" / tool).symlink_to(shutil.which(tool))
            r_inst = subprocess.run(
                ["bash", str(inst)],
                env={**env, "PATH": str(root / "bin")},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_inst.returncode, 0, r_inst.stdout + r_inst.stderr)
            self.assertIn("Not an Alinux4 system", r_inst.stdout)

            (root / "os-release").write_text("ID=alinux\nVERSION_ID=4\n", encoding="utf-8")
            r_alinux = subprocess.run(
                ["bash", str(inst)],
                env={**env, "PATH": str(root / "bin")},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(r_alinux.returncode, 0, r_alinux.stdout + r_alinux.stderr)
            self.assertNotIn("Not an Alinux4 system", r_alinux.stdout)

    def test_check_env_and_verify_env_fallback_to_alinux4_when_pretty_name_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(root, os_release_text="ID=alnx\nVERSION_ID=4\n")
            shutil.copy(SCRIPTS_DIR / "packages.sh", root)
            chk = root / "check-env.sh"
            ver = root / "verify-env.sh"
            _rewrite_script_os_release(SCRIPTS_DIR / "check-env.sh", chk, root / "os-release")
            _rewrite_script_os_release(SCRIPTS_DIR / "verify-env.sh", ver, root / "os-release")

            for tool in ("bash", "dirname", "grep", "head", "cut"):
                (root / "bin" / tool).symlink_to(shutil.which(tool))
            r_chk = subprocess.run(
                ["bash", str(chk)], env={**env, "PATH": str(root / "bin")},
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertIn("Alinux4", r_chk.stdout)
            self.assertIn("Required Packages:", r_chk.stdout)

            r_ver = subprocess.run(
                ["bash", str(ver)], env=env, capture_output=True, text=True, encoding="utf-8", check=False
            )
            self.assertIn("OS: Alinux4", r_ver.stdout)

    def test_build_kernel_falls_back_to_unknown_when_os_release_lacks_id_or_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _make_stub_env(root, os_release_text='NAME="Alinux"\nVERSION_ID="4"\n')
            _write_exec(root / "bin" / "nproc", "#!/bin/sh\necho 4\n")
            script = SCRIPTS_DIR / "build-kernel.sh"
            for candidate in (root / "os-release", root / "missing-os-release"):
                res = subprocess.run(
                    ["bash", str(script), "status"],
                    env={**env, "OS_RELEASE_FILE": str(candidate)},
                    capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("System detected: x86_64 (unknown)", res.stdout)


    def test_os_release_name_trims_whitespace_after_equals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            os_release = root / "os-release"
            os_release.write_text('PRETTY_NAME= "Alinux4"\n', encoding="utf-8")
            script = (
                f"source {shlex.quote(str(SCRIPTS_DIR / 'packages.sh'))}; "
                f"read_alinux_os_name {shlex.quote(str(os_release))}"
            )
            res = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout, "Alinux4\n")


if __name__ == "__main__":
    unittest.main()
