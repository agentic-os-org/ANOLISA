"""Regression tests for AgentSight packaging validation and rendering scripts."""

from __future__ import annotations

import hashlib
import importlib.util
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


AGENTSIGHT_ROOT = Path(__file__).resolve().parents[3]
PACKAGING_DIR = AGENTSIGHT_ROOT / "packaging"
RENDER_SCRIPT = PACKAGING_DIR / "systemd" / "render.py"
VALIDATE_STAGE_SCRIPT = PACKAGING_DIR / "validate-stage.py"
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
    header[0:4] = b"\x7fELF"
    header[4] = 2  # 64-bit
    header[5] = 1  # little-endian
    struct.pack_into("<H", header, 18, machine)
    return bytes(header)


def _make_macho(arch: str) -> bytes:
    cpu = 0x01000007 if arch == "x86_64" else 0x0100000C
    header = bytearray(32)
    header[0:4] = b"\xcf\xfa\xed\xfe"
    struct.pack_into("<I", header, 4, cpu)
    return bytes(header)


class TestRenderScriptSafety(unittest.TestCase):
    def test_render_writes_atomic_utf8_with_modes_and_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            launcher = root / "bin" / "agentsight-start"
            unitdir = root / "units"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(RENDER_SCRIPT),
                    "--bindir",
                    "/usr/local/bin",
                    "--launcher",
                    str(launcher),
                    "--unitdir",
                    str(unitdir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(stat.S_IMODE(launcher.stat().st_mode), 0o755)
            service = unitdir / "agentsight.service"
            self.assertEqual(stat.S_IMODE(service.stat().st_mode), 0o644)
            self.assertIn("ExecStart=/usr/local/bin/agentsight-start", service.read_text("utf-8"))

            outside = root / "outside.txt"
            outside.write_text("keep-me", encoding="utf-8")
            launcher.unlink()
            launcher.symlink_to(outside)
            symlink_proc = subprocess.run(
                [
                    sys.executable,
                    str(RENDER_SCRIPT),
                    "--bindir",
                    "/usr/local/bin",
                    "--launcher",
                    str(launcher),
                    "--unitdir",
                    str(unitdir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(symlink_proc.returncode, 0)
            self.assertIn("symlink", symlink_proc.stderr.lower())
            self.assertEqual(outside.read_text("utf-8"), "keep-me")

    def test_render_rejects_control_characters_and_blank_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = subprocess.run(
                [
                    sys.executable,
                    str(RENDER_SCRIPT),
                    "--bindir",
                    "/usr/bin\nExecStartPost=/bin/evil",
                    "--launcher",
                    str(root / "start"),
                    "--unitdir",
                    str(root / "units"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("newline", proc.stderr.lower())

            blank_proc = subprocess.run(
                [
                    sys.executable,
                    str(RENDER_SCRIPT),
                    "--bindir",
                    "/usr/bin",
                    "--binary",
                    "   ",
                    "--launcher",
                    str(root / "start"),
                    "--unitdir",
                    str(root / "units"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(blank_proc.returncode, 0)
            self.assertIn("--binary", blank_proc.stderr)


class TestValidateStageSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module("agentsight_validate_stage", VALIDATE_STAGE_SCRIPT)

    def test_tree_rejects_missing_dir_and_nested_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            destdir = root / "dest"
            destdir.mkdir()

            missing_proc = subprocess.run(
                [
                    sys.executable,
                    str(VALIDATE_STAGE_SCRIPT),
                    "--destdir",
                    str(destdir),
                    "--tree",
                    str(root / "missing-tree"),
                    "/usr/share/agentsight",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(missing_proc.returncode, 0)
            self.assertIn("missing built resource tree", missing_proc.stderr)

            src_tree = root / "tree"
            src_tree.mkdir()
            outside = root / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            (src_tree / "link.txt").symlink_to(outside)

            symlink_proc = subprocess.run(
                [
                    sys.executable,
                    str(VALIDATE_STAGE_SCRIPT),
                    "--destdir",
                    str(destdir),
                    "--tree",
                    str(src_tree),
                    "/usr/share/agentsight",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(symlink_proc.returncode, 0)
            self.assertIn("symlink", symlink_proc.stderr.lower())

    def test_validate_target_rejects_dotdot_traversal_and_glob_symlink_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            destdir = root / "dest"
            destdir.mkdir()
            with self.assertRaisesRegex(ValueError, r"\.\."):
                self.mod.validate_target(str(destdir), "/usr/bin/../../../etc/passwd", False)

            real_dir = root / "real"
            real_dir.mkdir()
            (real_dir / "item.txt").write_text("ok", encoding="utf-8")
            link_dir = root / "link"
            link_dir.symlink_to(real_dir)

            glob_proc = subprocess.run(
                [
                    sys.executable,
                    str(VALIDATE_STAGE_SCRIPT),
                    "--destdir",
                    str(destdir),
                    "--glob",
                    str(link_dir / "*.txt"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(glob_proc.returncode, 0)
            self.assertIn("symlink", glob_proc.stderr.lower())


class TestVerifyReleaseAndBinariesSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.verify_release_mod = _load_module("agentsight_verify_release", VERIFY_RELEASE_SCRIPT)
        self.verify_binaries_mod = _load_module("agentsight_verify_binaries", VERIFY_BINARIES_SCRIPT)

    def _write_valid_release_tree(self, root: Path, files_toml: str) -> Path:
        (root / "Cargo.toml").write_text(
            '[package]\nname = "agentsight"\nversion = "1.2.3"\n',
            encoding="utf-8",
        )
        contract = root / "contract.toml"
        contract.write_text(
            '[component]\nname = "agentsight"\nversion = "1.2.3"\n\n'
            '[component.platform]\nos = ["macos"]\narch = ["aarch64"]\n\n'
            f"{files_toml}",
            encoding="utf-8",
        )
        return contract

    def test_verify_release_rejects_unsupported_target_duplicate_and_traversal_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            contract = self._write_valid_release_tree(
                root,
                '[[component.layout.files]]\nsource = "bin/agentsight"\n',
            )
            self.assertEqual(
                self.verify_release_mod.verify_release(root, contract, "macos", "aarch64"),
                "1.2.3",
            )
            with self.assertRaises(SystemExit) as unsupported:
                self.verify_release_mod.verify_release(root, contract, "macos", "x86_64")
            self.assertIn("unsupported AgentSight raw target", str(unsupported.exception))

            dup_contract = self._write_valid_release_tree(
                root,
                '[[component.layout.files]]\nsource = "bin/agentsight"\n'
                '[[component.layout.files]]\nsource = "bin/agentsight"\n',
            )
            with self.assertRaises(SystemExit) as dup:
                self.verify_release_mod.verify_release(root, dup_contract, "macos", "aarch64")
            self.assertIn("duplicate layout source", str(dup.exception))

            traversal_contract = self._write_valid_release_tree(
                root,
                '[[component.layout.files]]\nsource = "../bin/agentsight"\n',
            )
            with self.assertRaises(SystemExit) as trav:
                self.verify_release_mod.verify_release(root, traversal_contract, "macos", "aarch64")
            self.assertIn("invalid layout source path", str(trav.exception))

            contract = self._write_valid_release_tree(
                root,
                '[[component.layout.files]]\nsource = "bin/agentsight"\n',
            )
            link_contract = root / "link.toml"
            link_contract.symlink_to(contract)
            with self.assertRaises(SystemExit) as sym:
                self.verify_release_mod.verify_release(root, link_contract, "macos", "aarch64")
            self.assertIn("symlink", str(sym.exception).lower())

            cli_sym = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_RELEASE_SCRIPT),
                    str(root),
                    str(link_contract),
                    "--os",
                    "macos",
                    "--arch",
                    "aarch64",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(cli_sym.returncode, 0)
            self.assertIn("symlink", cli_sym.stderr.lower())

            cli_ok = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_RELEASE_SCRIPT),
                    str(root),
                    str(contract),
                    "--os",
                    "macos",
                    "--arch",
                    "aarch64",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_ok.returncode, 0, cli_ok.stderr)
            self.assertEqual(cli_ok.stdout.strip(), "1.2.3")

    def test_verify_binaries_rejects_duplicates_symlinks_and_bad_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dir_a = root / "a"
            dir_b = root / "b"
            dir_a.mkdir()
            dir_b.mkdir()

            bin_a = dir_a / "agentsight"
            bin_b = dir_b / "agentsight"
            payload = _make_elf("x86_64")
            bin_a.write_bytes(payload)
            bin_b.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()

            meta = root / "build.toml"
            meta.write_text(
                'version = "1.2.3"\n'
                'target_os = "linux"\n'
                'target_arch = "x86_64"\n\n'
                "[binaries]\n"
                f'agentsight = "{digest}"\n',
                encoding="utf-8",
            )
            # Valid single binary passes
            self.verify_binaries_mod.verify_elf(bin_a, "x86_64")
            self.verify_binaries_mod.verify_build_metadata(meta, "1.2.3", "linux", "x86_64", [bin_a])

            # Duplicate binary basenames rejected
            with self.assertRaisesRegex(ValueError, "duplicate binary name"):
                self.verify_binaries_mod.verify_build_metadata(
                    meta, "1.2.3", "linux", "x86_64", [bin_a, bin_b]
                )

            # Symlinked binary rejected
            link_bin = root / "agentsight"
            link_bin.symlink_to(bin_a)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.verify_binaries_mod.verify_build_metadata(
                    meta, "1.2.3", "linux", "x86_64", [link_bin]
                )

            # Symlinked metadata rejected
            link_meta = root / "meta-link.toml"
            link_meta.symlink_to(meta)
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.verify_binaries_mod.verify_build_metadata(
                    link_meta, "1.2.3", "linux", "x86_64", [bin_a]
                )

            # Malformed SHA-256 rejected
            bad_meta = root / "bad.toml"
            bad_meta.write_text(
                'version = "1.2.3"\n'
                'target_os = "linux"\n'
                'target_arch = "x86_64"\n\n'
                "[binaries]\n"
                'agentsight = "not-a-sha256"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "invalid or missing SHA-256"):
                self.verify_binaries_mod.verify_build_metadata(
                    bad_meta, "1.2.3", "linux", "x86_64", [bin_a]
                )

            # Valid Mach-O check
            macho_bin = root / "agentsight-macos"
            macho_bin.write_bytes(_make_macho("aarch64"))
            self.verify_binaries_mod.verify_macho(macho_bin, "aarch64")


if __name__ == "__main__":
    unittest.main()
