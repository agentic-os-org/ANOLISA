#!/usr/bin/env python3
"""Unit and CLI regression tests for skillfs build metadata verification."""

from __future__ import annotations

import hashlib
import importlib.util
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "packaging/raw/verify-binaries.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("skillfs_verify_binaries", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _elf(arch: str = "x86_64") -> bytes:
    blob = bytearray(64)
    blob[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", blob, 18, {"x86_64": 62, "aarch64": 183}[arch])
    return bytes(blob)


class VerifyBinariesMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.binary = self.root / "skillfs"
        self.binary.write_bytes(_elf())
        self.metadata = self.root / "build.toml"
        self.digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()

    def _write_metadata(self, text: str) -> None:
        self.metadata.write_text(text, encoding="utf-8")

    def _valid_metadata(self, **overrides) -> str:
        values = {
            "version": '"1.0.0"',
            "target_os": '"linux"',
            "target_arch": '"x86_64"',
            "binaries": f'{{ skillfs = "{self.digest}" }}',
        }
        values.update(overrides)
        return (
            f"version = {values['version']}\n"
            f"target_os = {values['target_os']}\n"
            f"target_arch = {values['target_arch']}\n"
            f"binaries = {values['binaries']}\n"
        )

    def _run_cli(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                str(self.binary),
                "--arch",
                "x86_64",
                "--metadata",
                str(self.metadata),
                "--component-version",
                "1.0.0",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_valid_metadata_passes(self) -> None:
        self._write_metadata(self._valid_metadata())
        MOD.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        result = self._run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_malformed_metadata_shapes_raise_value_error_without_traceback(self) -> None:
        cases = [
            (self._valid_metadata(binaries='"skillfs"'), r"no valid \[binaries\] table"),
            (self._valid_metadata(binaries='["skillfs"]'), r"no valid \[binaries\] table"),
            (self._valid_metadata(binaries="3"), r"no valid \[binaries\] table"),
            (
                'version = "1.0.0"\ntarget_os = "linux"\ntarget_arch = "x86_64"\n',
                r"no valid \[binaries\] table",
            ),
            (self._valid_metadata(version="123"), "version does not match"),
            (self._valid_metadata(target_os='"windows"'), "target_os does not match"),
            (
                self._valid_metadata(
                    binaries=f'{{ skillfs = "{self.digest}", other = "{self.digest}" }}'
                ),
                "unexpected binaries",
            ),
            (self._valid_metadata(binaries='{ skillfs = 123 }'), "missing SHA-256"),
            (
                self._valid_metadata(binaries=f'{{ skillfs = "{"0" * 64}" }}'),
                "SHA-256 does not match",
            ),
        ]
        for text, expected in cases:
            with self.subTest(text=text[:40]):
                self._write_metadata(text)
                with self.assertRaisesRegex(ValueError, expected):
                    MOD.verify(self.binary, "x86_64", self.metadata, "1.0.0")
                result = self._run_cli()
                self.assertEqual(result.returncode, 1)
                self.assertIn("ERROR:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_missing_identity_field_is_a_validation_error(self) -> None:
        self._write_metadata(
            f'target_os = "linux"\ntarget_arch = "x86_64"\n'
            f'binaries = {{ skillfs = "{self.digest}" }}\n'
        )
        with self.assertRaisesRegex(ValueError, "build metadata version does not match"):
            MOD.verify(self.binary, "x86_64", self.metadata, "1.0.0")

    def test_undecodable_metadata_is_wrapped_as_validation_error(self) -> None:
        self.metadata.write_bytes(b'version = "\xff"\n')
        with self.assertRaisesRegex(ValueError, "cannot read build metadata:"):
            MOD.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        result = self._run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: cannot read build metadata:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_invalid_elf_checks_remain(self) -> None:
        self._write_metadata(self._valid_metadata())
        self.binary.write_bytes(b"\x7fELF\x02\x01" + b"\0" * 10)
        with self.assertRaisesRegex(ValueError, "not a 64-bit little-endian ELF"):
            MOD.verify(self.binary, "x86_64", self.metadata, "1.0.0")


if __name__ == "__main__":
    unittest.main()
