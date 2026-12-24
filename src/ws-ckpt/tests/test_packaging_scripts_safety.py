"""Regression tests for ws-ckpt packaging script path, UTF-8, and hash validation."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGING_DIR = Path(__file__).resolve().parents[1] / "packaging"
CHECK_INSTALL = PACKAGING_DIR / "check-install.py"
VERIFY_RELEASE = PACKAGING_DIR / "raw" / "verify-release.py"
VERIFY_BINARIES = PACKAGING_DIR / "raw" / "verify-binaries.py"


def _make_elf(arch: str, payload: bytes = b"ws-ckpt-test") -> bytes:
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 18, {"x86_64": 62, "aarch64": 183}[arch])
    return bytes(header) + payload


def _make_release_tree(root: Path, version: str = "1.2.3") -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "Cargo.toml").write_text(
        f'# UTF-8 注释\n[workspace.package]\nversion = "{version}"\n',
        encoding="utf-8",
    )
    rpm_dir = root / "packaging" / "anolisa" / "rpm"
    rpm_dir.mkdir(parents=True, exist_ok=True)
    (rpm_dir / "component.toml").write_text(
        f'[component]\nname = "ws-ckpt"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    contract = root / "contract.toml"
    contract.write_text(
        f'# UTF-8 合约\n[component]\nname = "ws-ckpt"\nversion = "{version}"\n'
        '[component.platform]\nos = ["linux"]\narch = ["x86_64", "aarch64"]\n'
        '[component.layout]\nmodes = ["system"]\n',
        encoding="utf-8",
    )
    plugin = root / "src" / "plugins" / "openclaw"
    (plugin / "dist").mkdir(parents=True, exist_ok=True)
    (plugin / "dist" / "index.js").write_text("export default {};\n", encoding="utf-8")
    (plugin / "package.json").write_text(
        json.dumps(
            {
                "name": "ws-ckpt-openclaw",
                "version": version,
                "main": "dist/index.js",
                "openclaw": {"extensions": ["dist/index.js"]},
            }
        ),
        encoding="utf-8",
    )
    (plugin / "package-lock.json").write_text(
        json.dumps({"version": version, "packages": {"": {"version": version}}}),
        encoding="utf-8",
    )
    (plugin / "openclaw.plugin.json").write_text(
        json.dumps({"id": "ws-ckpt", "description": "插件"}),
        encoding="utf-8",
    )
    return contract


def _c_locale_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["PYTHONUTF8"] = "0"
    env["PYTHONCOERCECLOCALE"] = "0"
    return env


class TestWsCkptCheckInstall(unittest.TestCase):
    def test_missing_cli_arguments_exits_cleanly(self) -> None:
        result = subprocess.run(
            [sys.executable, str(CHECK_INSTALL)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_rejects_malformed_target_and_control_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            resolved_tmp = str(Path(tmp).resolve())
            bad_target = subprocess.run(
                [sys.executable, str(CHECK_INSTALL), resolved_tmp, "file_without_colon"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_target.returncode, 0)
            self.assertIn("ERROR:", bad_target.stderr)
            self.assertNotIn("Traceback", bad_target.stderr)

            ctrl_target = subprocess.run(
                [
                    sys.executable,
                    str(CHECK_INSTALL),
                    resolved_tmp,
                    "file:/usr/bin/ws-ckpt\n/evil",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(ctrl_target.returncode, 0)
            self.assertIn("control characters", ctrl_target.stderr)

    def test_rejects_non_directory_destdir_and_nested_tree_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            file_dest = tmp_path / "not-a-dir"
            file_dest.write_text("x", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(CHECK_INSTALL), str(file_dest), "file:/bin/ws-ckpt"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("DESTDIR is not a directory", res.stderr)

            dest = tmp_path / "dest"
            tree = dest / "opt" / "plugin" / "nested"
            tree.mkdir(parents=True)
            outside = tmp_path / "outside"
            outside.mkdir()
            (tree / "linked_dir").symlink_to(outside)
            res_link = subprocess.run(
                [sys.executable, str(CHECK_INSTALL), str(dest), "tree:/opt/plugin"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_link.returncode, 0)
            self.assertIn("symlink", res_link.stderr)

    def test_fails_closed_on_unreadable_tree_subdir(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root bypasses directory read permission checks")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            dest = tmp_path / "dest"
            unreadable = dest / "opt" / "plugin" / "locked"
            unreadable.mkdir(parents=True)
            unreadable.chmod(0o000)
            try:
                res = subprocess.run(
                    [sys.executable, str(CHECK_INSTALL), str(dest), "tree:/opt/plugin"],
                    capture_output=True,
                    text=True,
                )
            finally:
                unreadable.chmod(0o755)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("ERROR:", res.stderr)
            self.assertNotIn("Traceback", res.stderr)


class TestWsCkptVerifyRelease(unittest.TestCase):
    def test_reads_utf8_manifests_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = _make_release_tree(root)
            res = subprocess.run(
                [
                    sys.executable,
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
                env=_c_locale_env(),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "1.2.3")

    def test_rejects_string_platform_and_malformed_types_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = _make_release_tree(root)
            contract.write_text(
                '[component]\nname = "ws-ckpt"\nversion = "1.2.3"\n'
                '[component.platform]\nos = "linux"\narch = ["x86_64"]\n'
                '[component.layout]\nmodes = ["system"]\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_RELEASE),
                    str(root),
                    str(contract),
                    "--os",
                    "lin",
                    "--arch",
                    "x86_64",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("ERROR:", res.stderr)
            self.assertNotIn("Traceback", res.stderr)

    def test_rejects_symlinked_manifest_and_symlinked_plugin_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = _make_release_tree(root)
            outside = root / "outside.js"
            outside.write_text("export default 1;\n", encoding="utf-8")
            entry = root / "src" / "plugins" / "openclaw" / "dist" / "index.js"
            entry.unlink()
            entry.symlink_to(outside)
            res = subprocess.run(
                [
                    sys.executable,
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
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("symlink", res.stderr)

            # Restore entry and make contract a symlink instead.
            entry.unlink()
            entry.write_text("export default {};\n", encoding="utf-8")
            linked_contract = root / "contract-link.toml"
            linked_contract.symlink_to(contract)
            res_contract = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_RELEASE),
                    str(root),
                    str(linked_contract),
                    "--os",
                    "linux",
                    "--arch",
                    "x86_64",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_contract.returncode, 0)
            self.assertIn("regular non-symlink", res_contract.stderr)


class TestWsCkptVerifyBinaries(unittest.TestCase):
    def test_accepts_uppercase_hex_and_utf8_metadata_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "ws-ckpt"
            blob = _make_elf("x86_64")
            binary.write_bytes(blob)
            digest = hashlib.sha256(blob).hexdigest().upper()
            meta = root / "build.toml"
            meta.write_text(
                f'# 构建元数据\nversion = "1.2.3"\ntarget_os = "linux"\ntarget_arch = "x86_64"\n'
                f'[binaries]\nws-ckpt = "{digest}"\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_BINARIES),
                    str(binary),
                    "--arch",
                    "x86_64",
                    "--metadata",
                    str(meta),
                    "--component-version",
                    "1.2.3",
                ],
                capture_output=True,
                text=True,
                env=_c_locale_env(),
            )
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_rejects_symlink_extra_binary_key_and_malformed_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "ws-ckpt"
            blob = _make_elf("aarch64")
            binary.write_bytes(blob)
            digest = hashlib.sha256(blob).hexdigest()

            linked_bin = root / "ws-ckpt-link"
            linked_bin.symlink_to(binary)
            res_link = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_BINARIES),
                    str(linked_bin),
                    "--arch",
                    "aarch64",
                    "--component-version",
                    "1.2.3",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_link.returncode, 0)
            self.assertIn("regular non-symlink", res_link.stderr)

            extra_meta = root / "extra.toml"
            extra_meta.write_text(
                f'version = "1.2.3"\ntarget_os = "linux"\ntarget_arch = "aarch64"\n'
                f'[binaries]\nws-ckpt = "{digest}"\nextra = "{digest}"\n',
                encoding="utf-8",
            )
            res_extra = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_BINARIES),
                    str(binary),
                    "--arch",
                    "aarch64",
                    "--metadata",
                    str(extra_meta),
                    "--component-version",
                    "1.2.3",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_extra.returncode, 0)
            self.assertIn("declare only ws-ckpt", res_extra.stderr)

            bad_hash_meta = root / "bad-hash.toml"
            bad_hash_meta.write_text(
                'version = "1.2.3"\ntarget_os = "linux"\ntarget_arch = "aarch64"\n'
                '[binaries]\nws-ckpt = "not-a-sha256"\n',
                encoding="utf-8",
            )
            res_bad = subprocess.run(
                [
                    sys.executable,
                    str(VERIFY_BINARIES),
                    str(binary),
                    "--arch",
                    "aarch64",
                    "--metadata",
                    str(bad_hash_meta),
                    "--component-version",
                    "1.2.3",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("64-character hex", res_bad.stderr)


if __name__ == "__main__":
    unittest.main()
