"""Regression tests for ws-ckpt verify-binaries.py build metadata validation."""

from __future__ import annotations

import hashlib
import importlib.util
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

COMPONENT = Path(__file__).resolve().parents[1]
SCRIPT = COMPONENT / "packaging/raw/verify-binaries.py"
ELF_MACHINES = {"x86_64": 62, "aarch64": 183}
IDENTITY = {"version": "1.0.0", "target_os": "linux", "target_arch": "x86_64"}


def _load() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("wsckpt_verify_binaries", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _elf_header(arch: str = "x86_64") -> bytes:
    blob = bytearray(64)
    blob[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", blob, 18, ELF_MACHINES[arch])
    return bytes(blob)


class VerifyBinariesMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ws-ckpt-verify-binaries-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.binary = self.root / "ws-ckpt"
        self.blob = _elf_header()
        self.binary.write_bytes(self.blob)
        self.metadata = self.root / "ws-ckpt-build.toml"
        self.module = _load()

    def write_metadata(self, text: str) -> Path:
        self.metadata.write_bytes(text.encode("utf-8"))
        return self.metadata

    def write_valid_metadata(
        self,
        *,
        arch: str = "x86_64",
        version: str = "1.0.0",
        os_name: str = "linux",
        digest: str | None = None,
    ) -> Path:
        if digest is None:
            digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        return self.write_metadata(
            f'version = "{version}"\n'
            f'target_os = "{os_name}"\n'
            f'target_arch = "{arch}"\n\n'
            "[binaries]\n"
            f'ws-ckpt = "{digest}"\n'
        )

    def run_cli(
        self,
        *,
        metadata: Path | None = None,
        binary: Path | None = None,
        arch: str = "x86_64",
        version: str = "1.0.0",
    ) -> subprocess.CompletedProcess[str]:
        command = [
            sys.executable,
            str(SCRIPT),
            str(binary or self.binary),
            "--arch",
            arch,
            "--component-version",
            version,
        ]
        if metadata is not None:
            command.extend(["--metadata", str(metadata)])
        return subprocess.run(command, capture_output=True, text=True)

    def test_valid_metadata_passes_for_supported_arches(self) -> None:
        for arch in ELF_MACHINES:
            with self.subTest(arch=arch):
                self.binary.write_bytes(_elf_header(arch))
                self.write_valid_metadata(arch=arch)
                self.module.verify(self.binary, arch, self.metadata, "1.0.0")

    def test_valid_metadata_without_metadata_file_passes(self) -> None:
        self.module.verify(self.binary, "x86_64", None, "1.0.0")

    def test_valid_metadata_accepts_uppercase_digest(self) -> None:
        digest = hashlib.sha256(self.blob).hexdigest().upper()
        self.write_valid_metadata(digest=digest)
        self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")

    def test_verify_build_metadata_direct_api(self) -> None:
        self.write_valid_metadata()
        self.module.verify_build_metadata(
            self.metadata, "1.0.0", "linux", "x86_64", [self.binary]
        )

    def test_non_table_binaries_rejected(self) -> None:
        for literal in ('"ws-ckpt"', '["ws-ckpt"]', "1", "true"):
            with self.subTest(literal=literal):
                self.write_metadata(
                    'version = "1.0.0"\n'
                    'target_os = "linux"\n'
                    'target_arch = "x86_64"\n'
                    f"binaries = {literal}\n"
                )
                with self.assertRaises(ValueError) as raised:
                    self.module.verify(
                        self.binary, "x86_64", self.metadata, "1.0.0"
                    )
                self.assertEqual(
                    str(raised.exception), "build metadata binaries must be a table"
                )

    def test_missing_binaries_table_rejected(self) -> None:
        self.write_metadata(
            'version = "1.0.0"\n'
            'target_os = "linux"\n'
            'target_arch = "x86_64"\n'
        )
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertEqual(
            str(raised.exception), "build metadata binaries must be a table"
        )

    def test_unexpected_binary_entry_rejected(self) -> None:
        digest = hashlib.sha256(self.blob).hexdigest()
        self.write_metadata(
            'version = "1.0.0"\n'
            'target_os = "linux"\n'
            'target_arch = "x86_64"\n\n'
            "[binaries]\n"
            f'ws-ckpt = "{digest}"\n'
            f'helper = "{digest}"\n'
        )
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertEqual(
            str(raised.exception), "unexpected build metadata binaries: helper"
        )

    def test_missing_wsckpt_hash_rejected(self) -> None:
        self.write_metadata(
            'version = "1.0.0"\n'
            'target_os = "linux"\n'
            'target_arch = "x86_64"\n\n'
            "[binaries]\n"
        )
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertEqual(
            str(raised.exception), "build metadata missing SHA-256 for ws-ckpt"
        )

    def test_non_string_wsckpt_hash_rejected(self) -> None:
        for literal in ("123", '["deadbeef"]', "true"):
            with self.subTest(literal=literal):
                self.write_metadata(
                    'version = "1.0.0"\n'
                    'target_os = "linux"\n'
                    'target_arch = "x86_64"\n\n'
                    "[binaries]\n"
                    f"ws-ckpt = {literal}\n"
                )
                with self.assertRaises(ValueError) as raised:
                    self.module.verify(
                        self.binary, "x86_64", self.metadata, "1.0.0"
                    )
                self.assertEqual(
                    str(raised.exception),
                    "build metadata missing SHA-256 for ws-ckpt",
                )

    def test_hash_mismatch_rejected(self) -> None:
        self.write_valid_metadata(digest="0" * 64)
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertEqual(
            str(raised.exception),
            "ws-ckpt SHA-256 does not match build metadata",
        )

    def test_malformed_digest_rejected(self) -> None:
        self.write_valid_metadata(digest="not-a-digest")
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertEqual(
            str(raised.exception),
            "ws-ckpt SHA-256 does not match build metadata",
        )

    def test_missing_identity_fields_rejected(self) -> None:
        digest = hashlib.sha256(self.blob).hexdigest()
        for missing in IDENTITY:
            with self.subTest(missing=missing):
                lines = [
                    f'{key} = "{value}"'
                    for key, value in IDENTITY.items()
                    if key != missing
                ]
                lines.extend(["", "[binaries]", f'ws-ckpt = "{digest}"'])
                self.write_metadata("\n".join(lines) + "\n")
                with self.assertRaises(ValueError) as raised:
                    self.module.verify(
                        self.binary, "x86_64", self.metadata, "1.0.0"
                    )
                self.assertIn(
                    f"build metadata {missing} does not match",
                    str(raised.exception),
                )

    def test_non_string_identity_fields_rejected(self) -> None:
        digest = hashlib.sha256(self.blob).hexdigest()
        for key, literal in (
            ("version", "1"),
            ("target_os", "true"),
            ("target_arch", "62"),
        ):
            with self.subTest(key=key):
                values = dict(IDENTITY)
                lines = []
                for name, value in values.items():
                    if name == key:
                        lines.append(f"{name} = {literal}")
                    else:
                        lines.append(f'{name} = "{value}"')
                lines.extend(["", "[binaries]", f'ws-ckpt = "{digest}"'])
                self.write_metadata("\n".join(lines) + "\n")
                with self.assertRaises(ValueError) as raised:
                    self.module.verify(
                        self.binary, "x86_64", self.metadata, "1.0.0"
                    )
                self.assertIn(
                    f"build metadata {key} does not match",
                    str(raised.exception),
                )

    def test_identity_mismatches_rejected(self) -> None:
        for overrides, expected in (
            ({"version": "9.9.9"}, "build metadata version does not match 1.0.0"),
            ({"os_name": "darwin"}, "build metadata target_os does not match linux"),
            (
                {"arch": "aarch64"},
                "build metadata target_arch does not match x86_64",
            ),
        ):
            with self.subTest(overrides=overrides):
                self.write_valid_metadata(**overrides)
                with self.assertRaises(ValueError) as raised:
                    self.module.verify(
                        self.binary, "x86_64", self.metadata, "1.0.0"
                    )
                self.assertEqual(str(raised.exception), expected)

    def test_undecodable_metadata_reported(self) -> None:
        self.metadata.write_bytes(b'version = "\xff"\n')
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertNotIsInstance(raised.exception, UnicodeDecodeError)
        self.assertIn("cannot read build metadata", str(raised.exception))
        result = self.run_cli(metadata=self.metadata)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: cannot read build metadata", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_malformed_toml_reported(self) -> None:
        self.write_metadata("version = [\n")
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertIn("cannot read build metadata", str(raised.exception))
        result = self.run_cli(metadata=self.metadata)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: cannot read build metadata", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_metadata_file_reported(self) -> None:
        missing = self.root / "missing.toml"
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", missing, "1.0.0")
        self.assertIn("cannot read build metadata", str(raised.exception))
        result = self.run_cli(metadata=missing)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: cannot read build metadata", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_invalid_elf_rejected(self) -> None:
        self.write_valid_metadata()
        self.binary.write_bytes(b"short")
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertIn("not a 64-bit little-endian ELF executable", str(raised.exception))

        self.binary.write_bytes(_elf_header("aarch64"))
        with self.assertRaises(ValueError) as raised:
            self.module.verify(self.binary, "x86_64", self.metadata, "1.0.0")
        self.assertIn("ELF architecture does not match x86_64", str(raised.exception))

    def test_cli_valid_metadata_succeeds(self) -> None:
        self.write_valid_metadata()
        result = self.run_cli(metadata=self.metadata)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_cli_reports_non_table_binaries_without_traceback(self) -> None:
        self.write_metadata(
            'version = "1.0.0"\n'
            'target_os = "linux"\n'
            'target_arch = "x86_64"\n'
            'binaries = "ws-ckpt"\n'
        )
        result = self.run_cli(metadata=self.metadata)
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "ERROR: build metadata binaries must be a table", result.stderr
        )
        self.assertNotIn("Traceback", result.stderr)

    def test_cli_reports_missing_identity_without_traceback(self) -> None:
        digest = hashlib.sha256(self.blob).hexdigest()
        self.write_metadata(
            'target_os = "linux"\n'
            'target_arch = "x86_64"\n\n'
            "[binaries]\n"
            f'ws-ckpt = "{digest}"\n'
        )
        result = self.run_cli(metadata=self.metadata)
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "ERROR: build metadata version does not match 1.0.0", result.stderr
        )
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
