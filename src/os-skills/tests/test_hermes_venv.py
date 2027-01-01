"""Hermes updates must not recreate unrelated paths named venv."""

import os
import shutil
import subprocess
import tempfile
import unittest
import venv
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires Bash")
class HermesVenvTests(unittest.TestCase):
    def setup_venv(
        self, root: Path, distro: str, *options: str
    ) -> subprocess.CompletedProcess[str]:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        # Only replace the environment builders. Run the actual reuse and removal checks.
        harness = (
            source.removesuffix("main")
            + r"""
record_create() { printf '%s\n' "$*" > created; }
UV_CMD=record_create
PYTHON_PATH=record_create
setup_venv
echo "ready=$VENV_DEPS_OK"
"""
        )
        return subprocess.run(
            [BASH, "-s", "--", "--dir", str(root), *options],
            input=harness,
            cwd=root,
            env={"HOME": str(root), "PATH": os.environ["PATH"], "DISTRO": distro},
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_preserves_unrecognized_paths(self) -> None:
        for distro in ("linux", "termux"):
            for kind in ("directory", "file", "link", "dangling", "linked-config"):
                with (
                    self.subTest(distro=distro, kind=kind),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    target = root / "venv"
                    if kind == "file":
                        target.write_bytes(b"keep")
                    elif kind == "dangling":
                        target.symlink_to("missing")
                    else:
                        if kind == "link":
                            (root / "shared").mkdir()
                            target.symlink_to("shared", target_is_directory=True)
                        else:
                            target.mkdir()
                        (target / "notes").write_bytes(b"keep")
                        if kind == "linked-config":
                            (root / "config").write_bytes(b"home = /usr/bin\n")
                            (target / "pyvenv.cfg").symlink_to("../config")

                    result = self.setup_venv(root, distro)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("venv", result.stdout + result.stderr)
                    self.assertFalse((root / "created").exists())
                    if kind == "file":
                        self.assertEqual(target.read_bytes(), b"keep")
                    elif kind == "dangling":
                        self.assertEqual(os.readlink(target), "missing")
                    else:
                        self.assertEqual((target / "notes").read_bytes(), b"keep")
                        if kind == "link":
                            self.assertEqual(os.readlink(target), "shared")
                        if kind == "linked-config":
                            self.assertTrue((target / "pyvenv.cfg").is_symlink())

    def test_symlinked_venv_component_is_never_executed(self) -> None:
        for kind in ("venv", "pyvenv.cfg", "bin"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                calls = root / "interpreter-called"
                target = root / "venv"
                if kind == "venv":
                    external = root / "external-venv"
                    bin_dir = external / "bin"
                    bin_dir.mkdir(parents=True)
                    (external / "pyvenv.cfg").write_text(
                        "home = /usr/bin\n", encoding="utf-8"
                    )
                    target.symlink_to(external, target_is_directory=True)
                elif kind == "bin":
                    target.mkdir()
                    (target / "pyvenv.cfg").write_text(
                        "home = /usr/bin\n", encoding="utf-8"
                    )
                    external = root / "external-bin"
                    bin_dir = external
                    bin_dir.mkdir()
                    (target / "bin").symlink_to(external, target_is_directory=True)
                else:
                    target.mkdir()
                    bin_dir = target / "bin"
                    bin_dir.mkdir()
                    config = root / "external-pyvenv.cfg"
                    config.write_text("home = /usr/bin\n", encoding="utf-8")
                    (target / "pyvenv.cfg").symlink_to(config)
                python = bin_dir / "python"
                python.write_text(
                    f"#!/bin/sh\necho called >> '{calls}'\nexit 0\n",
                    encoding="utf-8",
                )
                python.chmod(0o755)
                (bin_dir / "hermes").touch(mode=0o755)

                result = self.setup_venv(root, "linux")

                self.assertFalse(calls.exists(), "untrusted interpreter was executed")
                if kind == "bin":
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue((root / "created").exists())
                    self.assertTrue(python.exists(), "symlink target must not be removed")
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((root / "created").exists())
                self.assertFalse((target / ".hermes-deps-pending").exists())

    def test_reuse_requires_an_import_outside_the_checkout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hermes checkout ") as directory:
            root = Path(directory)
            package = root / "hermes_cli"
            package.mkdir()
            (package / "__init__.py").touch()
            venv.EnvBuilder(with_pip=False).create(root / "venv")
            python = root / "venv/bin/python"
            (root / "venv/bin/hermes").touch(mode=0o755)
            site = Path(subprocess.check_output(
                [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                text=True,
            ).strip())
            self.assertIn((root / "venv").resolve(), site.resolve().parents)
            # Keep pip check green without installing any packages or using the network.
            (site / "pip.py").write_text("import sys\nsys.exit(sys.argv[1:] != ['check'])\n")
            source = SCRIPT.read_text(encoding="utf-8").rstrip()
            self.assertTrue(source.endswith("\nmain"))
            harness = source.removesuffix("main") + "\ncheck_venv_deps_satisfied\n"

            def probe(pythonpath):
                return subprocess.run(
                    [BASH, "-s", "--", "--dir", str(root)],
                    cwd=root, input=harness, capture_output=True, text=True, timeout=10,
                    env={"HOME": str(root), "PATH": os.environ["PATH"],
                         "DISTRO": "linux", "PYTHONPATH": pythonpath},
                )

            for pythonpath in ("", str(root)):
                with self.subTest(pythonpath=pythonpath):
                    self.assertNotEqual(probe(pythonpath).returncode, 0)

            # A healthy editable installation makes the same checkout visible via site.
            (site / "hermes.pth").write_text(f"{root}\n", encoding="utf-8")
            result = probe("")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reuse_probe_rejects_untrusted_venv_without_execution(self) -> None:
        for kind in ("venv", "pyvenv.cfg"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                calls = root / "interpreter-called"
                target = root / "venv"
                external = root / f"external-{kind.replace('.', '-')}"
                bin_dir = external / "bin"
                bin_dir.mkdir(parents=True)
                (external / "pyvenv.cfg").write_text(
                    "home = /usr/bin\n", encoding="utf-8"
                )
                python = bin_dir / "python"
                python.write_text(
                    f"#!/bin/sh\necho called >> '{calls}'\nexit 0\n",
                    encoding="utf-8",
                )
                python.chmod(0o755)
                (bin_dir / "hermes").touch(mode=0o755)
                if kind == "venv":
                    target.symlink_to(external, target_is_directory=True)
                else:
                    target.mkdir()
                    (target / "bin").mkdir()
                    (target / "bin/python").symlink_to(python)
                    (target / "bin/hermes").touch(mode=0o755)
                    (target / "pyvenv.cfg").symlink_to(external / "pyvenv.cfg")
                source = SCRIPT.read_text(encoding="utf-8").rstrip()
                harness = (
                    source.removesuffix("main")
                    + "\ncheck_venv_deps_satisfied\n"
                )
                result = subprocess.run(
                    [BASH, "-s", "--", "--dir", str(root)],
                    input=harness,
                    cwd=root,
                    env={"HOME": str(root), "PATH": os.environ["PATH"], "DISTRO": "linux"},
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(calls.exists(), "untrusted interpreter was executed")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires named pipes")
    def test_occupied_hermes_entry_is_not_reused_or_removed(self) -> None:
        for kind in ("directory", "fifo", "executable-link"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                entry = root / "venv/bin/hermes"
                entry.parent.mkdir(parents=True)
                (root / "venv/pyvenv.cfg").touch()
                python = entry.with_name("python")
                python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                python.chmod(0o755)
                if kind == "directory":
                    entry.mkdir()
                    (entry / "keep").touch()
                elif kind == "fifo":
                    os.mkfifo(entry, 0o755)
                else:
                    entry.symlink_to(python)

                result = self.setup_venv(root, "linux")
                output = result.stdout + result.stderr
                self.assertFalse((root / "created").exists(), output)
                if kind == "executable-link":
                    self.assertEqual(result.returncode, 0, output)
                    self.assertIn("ready=true", output)
                    self.assertTrue(entry.is_symlink())
                else:
                    self.assertNotEqual(result.returncode, 0, output)
                    self.assertIn("venv/bin/hermes", output)
                    if kind == "directory":
                        self.assertTrue((entry / "keep").is_file())
                    else:
                        self.assertTrue(entry.is_fifo())

    def test_setup_path_keeps_working_link_when_entry_is_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entry = root / "venv/bin/hermes"
            entry.mkdir(parents=True)
            link = root / ".local/bin/hermes"
            link.parent.mkdir(parents=True)
            link.symlink_to(BASH)
            source = SCRIPT.read_text(encoding="utf-8").rstrip()
            harness = source.removesuffix("main") + "\nsetup_path\n"
            result = subprocess.run(
                [BASH, "-s", "--", "--dir", td],
                input=harness,
                cwd=root,
                env={"HOME": td, "PATH": os.environ["PATH"], "DISTRO": "linux", "SHELL": BASH},
                capture_output=True, text=True, timeout=10,
            )
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertTrue(link.samefile(BASH), output)
            self.assertIn("hermes entry point", output)
            self.assertNotIn("hermes command ready", output)
            self.assertFalse((root / ".bashrc").exists())

    def test_recreates_incomplete_virtual_environment(self) -> None:
        for distro in ("linux", "termux"):
            with self.subTest(distro=distro), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                target = root / "venv"
                target.mkdir()
                (target / "pyvenv.cfg").write_text(
                    "home = /usr/bin\n", encoding="utf-8"
                )
                result = self.setup_venv(root, distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(target.exists())
                command = (root / "created").read_text(encoding="utf-8").strip()
                if distro == "termux":
                    self.assertEqual(command, "-m venv venv")
                else:
                    self.assertIn("venv venv --python", command)

    def test_no_venv_leaves_existing_directory_alone(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "venv"
            target.mkdir()
            (target / "notes").write_bytes(b"keep")
            result = self.setup_venv(root, "linux", "--no-venv")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((target / "notes").read_bytes(), b"keep")
            self.assertFalse((root / "created").exists())
