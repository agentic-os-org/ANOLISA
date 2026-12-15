#!/usr/bin/env python3
"""Regression tests for non-mapping TOML sections in skillfs raw verify scripts."""

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RAW_DIR = Path(__file__).resolve().parents[1] / "packaging" / "raw"
VERIFY_BINARIES = RAW_DIR / "verify-binaries.py"
VERIFY_RELEASE = RAW_DIR / "verify-release.py"


class TestRawVerifyScripts(unittest.TestCase):
    def test_verify_binaries_rejects_non_mapping_binaries_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            elf = root / "skillfs"
            elf.write_bytes(b"\x7fELF\x02\x01" + b"\x00" * 12 + (62).to_bytes(2, "little") + b"\x00" * 44)
            meta = root / "build.toml"
            meta.write_text(
                'version = "0.1.0"\ntarget_os = "linux"\ntarget_arch = "x86_64"\nbinaries = "oops"\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VERIFY_BINARIES),
                    str(elf),
                    "--arch",
                    "x86_64",
                    "--metadata",
                    str(meta),
                    "--component-version",
                    "0.1.0",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertIn("ERROR:", proc.stderr)

    def test_verify_release_rejects_non_mapping_component_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text(
                '[workspace.package]\nversion = "0.1.0"\n',
                encoding="utf-8",
            )
            contract = root / "contract.toml"
            contract.write_text('component = "not-a-table"\n', encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VERIFY_RELEASE),
                    str(root),
                    str(contract),
                    "--os",
                    "linux",
                    "--arch",
                    "x86_64",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertIn("ERROR:", proc.stderr)

    def test_verify_binaries_accepts_valid_elf_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob = b"\x7fELF\x02\x01" + b"\x00" * 12 + (62).to_bytes(2, "little") + b"\x00" * 44
            elf = root / "skillfs"
            elf.write_bytes(blob)
            digest = hashlib.sha256(blob).hexdigest()
            meta = root / "build.toml"
            meta.write_text(
                'version = "0.1.0"\n'
                'target_os = "linux"\n'
                'target_arch = "x86_64"\n'
                f'[binaries]\nskillfs = "{digest}"\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(VERIFY_BINARIES),
                    str(elf),
                    "--arch",
                    "x86_64",
                    "--metadata",
                    str(meta),
                    "--component-version",
                    "0.1.0",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
