"""Regression tests for skillfs packaging and release verification scripts."""

from __future__ import annotations

import hashlib
import importlib.util
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SKILLFS_ROOT = Path(__file__).resolve().parents[1]
PACKAGING_DIR = SKILLFS_ROOT / "packaging"
CHECK_INSTALL_SCRIPT = PACKAGING_DIR / "check-install.py"
VERIFY_RELEASE_SCRIPT = PACKAGING_DIR / "raw" / "verify-release.py"
VERIFY_BINARIES_SCRIPT = PACKAGING_DIR / "raw" / "verify-binaries.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_elf(arch: str) -> bytes:
    machine = 62 if arch == "x86_64" else 183
    header = bytearray(64)
    header[0:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 18, machine)
    return bytes(header)


class TestCheckInstallSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("skillfs_check_install", CHECK_INSTALL_SCRIPT)

    def test_rejects_file_destdir_malformed_target_and_nested_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            file_destdir = root / "not-a-dir"
            file_destdir.write_text("file", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DESTDIR is not a directory"):
                self.mod.validate(str(file_destdir), [])

            destdir = root / "dest"
            destdir.mkdir()
            with self.assertRaisesRegex(ValueError, "invalid installation target"):
                self.mod.validate(str(destdir), ["missing-colon"])

            with self.assertRaisesRegex(ValueError, "newline or NUL"):
                self.mod.validate(str(destdir), ["file:/usr/bin/skillfs\n"])

            tree = destdir / "usr" / "share" / "skillfs"
            tree.mkdir(parents=True)
            outside = root / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            (tree / "link.txt").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.mod.validate(str(destdir), ["tree:/usr/share/skillfs"])

    def test_cli_reports_clean_error_when_missing_destdir_argument(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(CHECK_INSTALL_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ERROR:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


class TestVerifyReleaseSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("skillfs_verify_release", VERIFY_RELEASE_SCRIPT)

    def _populate_valid_tree(self, root: Path, *, platform_toml: str | None = None) -> Path:
        (root / "Cargo.toml").write_text(
            '[workspace.package]\nversion = "0.9.1"\n',
            encoding="utf-8",
        )
        rpm_dir = root / "packaging" / "anolisa" / "rpm"
        rpm_dir.mkdir(parents=True, exist_ok=True)
        (rpm_dir / "component.toml").write_text(
            '[component]\nname = "skillfs"\nversion = "0.9.1"\n',
            encoding="utf-8",
        )
        skill_dir = root / "docs" / "skills" / "skillfs-mount"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# skillfs\n", encoding="utf-8")

        contract = root / "contract.toml"
        plat = platform_toml or 'os = ["linux"]\narch = ["x86_64", "aarch64"]\n'
        contract.write_text(
            '[component]\nname = "skillfs"\nversion = "0.9.1"\n\n'
            f"[component.platform]\n{plat}\n"
            '[component.layout]\nmodes = ["system"]\n',
            encoding="utf-8",
        )
        return contract

    def test_rejects_string_platform_substring_symlinks_and_malformed_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            contract = self._populate_valid_tree(root)
            self.assertEqual(self.mod.verify(root, contract, "linux", "x86_64"), "0.9.1")

            # String platform.os must not allow substring matching ("lin" in "linux")
            bad_plat_contract = self._populate_valid_tree(
                root,
                platform_toml='os = "linux"\narch = ["x86_64"]\n',
            )
            with self.assertRaisesRegex(ValueError, "does not support"):
                self.mod.verify(root, bad_plat_contract, "lin", "x86_64")

            # Symlinked contract rejected
            link_contract = root / "link.toml"
            link_contract.symlink_to(contract)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.mod.verify(root, link_contract, "linux", "x86_64")

            # Symlinked SKILL.md rejected
            valid_contract = self._populate_valid_tree(root)
            outside = root / "outside.md"
            outside.write_text("# outside\n", encoding="utf-8")
            skill_md = root / "docs" / "skills" / "skillfs-mount" / "SKILL.md"
            skill_md.unlink()
            skill_md.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.mod.verify(root, valid_contract, "linux", "x86_64")

            # Non-table [workspace] raises ValueError instead of TypeError
            (root / "Cargo.toml").write_text('workspace = "broken"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing table"):
                self.mod.verify(root, valid_contract, "linux", "x86_64")


class TestVerifyBinariesSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("skillfs_verify_binaries", VERIFY_BINARIES_SCRIPT)

    def test_rejects_symlinks_unexpected_binaries_and_accepts_uppercase_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            binary = root / "skillfs"
            payload = _make_elf("aarch64")
            binary.write_bytes(payload)
            digest_upper = hashlib.sha256(payload).hexdigest().upper()

            meta = root / "build.toml"
            meta.write_text(
                'version = "0.9.1"\n'
                'target_os = "linux"\n'
                'target_arch = "aarch64"\n\n'
                "[binaries]\n"
                f'skillfs = "{digest_upper}"\n',
                encoding="utf-8",
            )
            self.mod.verify(binary, "aarch64", meta, "0.9.1")

            # Symlinked binary rejected
            link_bin = root / "skillfs-link"
            link_bin.symlink_to(binary)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.mod.verify(link_bin, "aarch64", meta, "0.9.1")

            # Symlinked metadata rejected
            link_meta = root / "meta-link.toml"
            link_meta.symlink_to(meta)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.mod.verify(binary, "aarch64", link_meta, "0.9.1")

            # Unexpected extra binary entry in metadata rejected
            extra_meta = root / "extra.toml"
            extra_meta.write_text(
                'version = "0.9.1"\n'
                'target_os = "linux"\n'
                'target_arch = "aarch64"\n\n'
                "[binaries]\n"
                f'skillfs = "{digest_upper.lower()}"\n'
                f'extra = "{digest_upper.lower()}"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "unexpected binaries"):
                self.mod.verify(binary, "aarch64", extra_meta, "0.9.1")

            # Malformed SHA-256 rejected
            bad_meta = root / "bad.toml"
            bad_meta.write_text(
                'version = "0.9.1"\n'
                'target_os = "linux"\n'
                'target_arch = "aarch64"\n\n'
                "[binaries]\n"
                'skillfs = "not-a-valid-sha256"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "invalid or missing skillfs SHA-256"):
                self.mod.verify(binary, "aarch64", bad_meta, "0.9.1")


if __name__ == "__main__":
    unittest.main()
