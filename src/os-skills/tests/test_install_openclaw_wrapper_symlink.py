#!/usr/bin/env python3
"""Regression tests for symlinked install-openclaw.sh wrappers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WRAPPER_SH = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install-openclaw.sh"
)
INSTALL_PY = WRAPPER_SH.with_name("install_openclaw.py")


class TestInstallOpenclawWrapperSymlink(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")
        if not WRAPPER_SH.is_file():
            raise unittest.SkipTest(f"missing wrapper: {WRAPPER_SH}")
        if not INSTALL_PY.is_file():
            raise unittest.SkipTest(f"missing installer: {INSTALL_PY}")

    def _symlink_tree(self, root: Path) -> Path:
        entry = root / "entry"
        entry.symlink_to(WRAPPER_SH)
        bindir = root / "bin"
        bindir.mkdir()
        link = bindir / "install-openclaw"
        link.symlink_to(Path("..") / "entry")
        return link

    def _stub_python(self, root: Path, out_json: Path) -> Path:
        bindir = root / "python-bin"
        bindir.mkdir()
        stub = bindir / "python3"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['CAPTURE_ARGV_PATH'], 'w', encoding='utf-8') as f:\n"
            "    json.dump(sys.argv[1:], f)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return bindir

    def _run(self, root: Path, argv: list[str]) -> tuple[subprocess.CompletedProcess[str], list[str] | None]:
        out_json = root / "captured_argv.json"
        stub_bin = self._stub_python(root, out_json)
        env = dict(os.environ)
        env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["CAPTURE_ARGV_PATH"] = str(out_json)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [self.bash, str(root / "bin" / "install-openclaw"), *argv],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        captured = (
            json.loads(out_json.read_text(encoding="utf-8"))
            if out_json.is_file()
            else None
        )
        return proc, captured

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_symlinked_wrapper_resolves_installer_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._symlink_tree(root)
            proc, captured = self._run(root, ["--provider", "coding", "--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            captured,
            [str(INSTALL_PY), "--billing", "coding", "--help"],
        )

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_direct_symlink_wrapper_resolves_installer_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            (bindir / "install-openclaw").symlink_to(WRAPPER_SH)
            chose = bindir / "install-openclaw"
            out_json = root / "captured_argv.json"
            stub_bin = self._stub_python(root, out_json)
            env = dict(os.environ)
            env["PATH"] = f"{stub_bin}{os.pathsep}{env.get('PATH', '')}"
            env["CAPTURE_ARGV_PATH"] = str(out_json)
            proc = subprocess.run(
                [self.bash, str(chose), "--apikey", "sk-test", "--help"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            captured = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            captured,
            [str(INSTALL_PY), "--api-key", "sk-test", "--help"],
        )


if __name__ == "__main__":
    unittest.main()
