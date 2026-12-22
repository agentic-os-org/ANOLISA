"""Hermes updates must not recreate unrelated paths named venv."""

import os
import shutil
import subprocess
import tempfile
import unittest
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
