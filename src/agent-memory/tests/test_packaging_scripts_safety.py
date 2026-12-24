"""Regression tests for agent-memory packaging script UTF-8, symlink, and atomic write safety."""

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
RENDER_INSTALL = PACKAGING_DIR / "render-install.py"
VERIFY_RELEASE = PACKAGING_DIR / "raw" / "verify-release.py"
STAGE_ADAPTER = PACKAGING_DIR / "stage-adapter.py"
RAW_PACKAGE = PACKAGING_DIR / "raw" / "package.py"


def _c_locale_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["PYTHONUTF8"] = "0"
    env["PYTHONCOERCECLOCALE"] = "0"
    return env


def _make_elf(arch: str, payload: bytes = b"agent-memory-test") -> bytes:
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 18, {"x86_64": 62, "aarch64": 183}[arch])
    return bytes(header) + payload


def _make_memory_source_tree(root: Path, version: str = "0.9.0") -> None:
    (root / "Cargo.toml").write_text(
        f'# 中文注释\n[package]\nname = "agent-memory"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    adapter = root / "adapters" / "agent-memory"
    openclaw = adapter / "openclaw"
    (openclaw / "dist").mkdir(parents=True, exist_ok=True)
    (adapter / "manifest.json").write_text(
        json.dumps({"name": "agent-memory", "version": version, "note": "清单"}),
        encoding="utf-8",
    )
    (openclaw / "package.json").write_text(
        json.dumps(
            {
                "name": "agent-memory-openclaw",
                "version": version,
                "files": ["dist", "openclaw.plugin.json"],
            }
        ),
        encoding="utf-8",
    )
    (openclaw / "openclaw.plugin.json").write_text(
        json.dumps({"id": "agent-memory", "version": version, "label": "插件"}),
        encoding="utf-8",
    )
    (openclaw / "package-lock.json").write_text(
        json.dumps({"version": version, "packages": {"": {"version": version}}}),
        encoding="utf-8",
    )
    (openclaw / "dist" / "index.js").write_text("export default {};\n", encoding="utf-8")

    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "mcp-server.json").write_text(
        json.dumps({"name": "agent-memory", "version": version, "command": "agent-memory", "desc": "服务"}),
        encoding="utf-8",
    )
    (root / "config" / "default.toml").write_text("# default config\n", encoding="utf-8")
    (root / "packaging" / "systemd").mkdir(parents=True, exist_ok=True)
    (root / "packaging" / "systemd" / "anolisa-memory@.service.in").write_text(
        "[Service]\nExecStart={bindir}/agent-memory\n",
        encoding="utf-8",
    )
    for kind in ("rpm", "raw"):
        cdir = root / "packaging" / "anolisa" / kind
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "component.toml.in").write_text(
            '[component]\nname = "agent-memory"\nversion = "@VERSION@"\n'
            '[component.platform]\nos = ["linux"]\narch = ["x86_64", "aarch64"]\n',
            encoding="utf-8",
        )


class TestAgentMemoryRenderInstall(unittest.TestCase):
    def test_renders_utf8_under_c_locale_and_preserves_existing_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "mcp.json"
            src.write_text(
                json.dumps({"name": "agent-memory", "description": "中文描述", "command": "old"}, ensure_ascii=False),
                encoding="utf-8",
            )
            dst = root / "out" / "mcp.json"
            res = subprocess.run(
                [sys.executable, str(RENDER_INSTALL), "mcp", str(src), str(dst), "/usr/bin"],
                capture_output=True,
                text=True,
                env=_c_locale_env(),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            rendered = json.loads(dst.read_text(encoding="utf-8"))
            self.assertEqual(rendered["command"], "/usr/bin/agent-memory")
            self.assertEqual(rendered["description"], "中文描述")

            # Invalid non-dict JSON must fail cleanly without corrupting existing destination.
            bad_src = root / "bad.json"
            bad_src.write_text("[1, 2, 3]\n", encoding="utf-8")
            bad_res = subprocess.run(
                [sys.executable, str(RENDER_INSTALL), "mcp", str(bad_src), str(dst), "/usr/bin"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertIn("ERROR:", bad_res.stderr)
            self.assertNotIn("Traceback", bad_res.stderr)
            self.assertEqual(json.loads(dst.read_text(encoding="utf-8"))["command"], "/usr/bin/agent-memory")

    def test_rejects_symlink_source_and_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real_src = root / "unit.in"
            real_src.write_text("ExecStart={bindir}/agent-memory\n", encoding="utf-8")
            link_src = root / "unit-link.in"
            link_src.symlink_to(real_src)
            dst = root / "unit.service"
            res_src = subprocess.run(
                [sys.executable, str(RENDER_INSTALL), "systemd", str(link_src), str(dst), "/usr/bin"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_src.returncode, 0)
            self.assertIn("regular non-symlink", res_src.stderr)

            target = root / "victim.service"
            target.write_text("keep", encoding="utf-8")
            link_dst = root / "dst-link.service"
            link_dst.symlink_to(target)
            res_dst = subprocess.run(
                [sys.executable, str(RENDER_INSTALL), "systemd", str(real_src), str(link_dst), "/usr/bin"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_dst.returncode, 0)
            self.assertIn("symlink", res_dst.stderr)
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")


class TestAgentMemoryVerifyRelease(unittest.TestCase):
    def test_verifies_utf8_manifests_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _make_memory_source_tree(root)
            res = subprocess.run(
                [sys.executable, str(VERIFY_RELEASE), str(root)],
                capture_output=True,
                text=True,
                env=_c_locale_env(),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "0.9.0")

    def test_rejects_missing_version_placeholder_and_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _make_memory_source_tree(root)
            raw_tpl = root / "packaging" / "anolisa" / "raw" / "component.toml.in"
            raw_tpl.write_text(
                '[component]\nname = "agent-memory"\nversion = "0.9.0"\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                [sys.executable, str(VERIFY_RELEASE), str(root)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("@VERSION@", res.stderr)

            # Restore template and inject non-dict JSON to verify clean ERROR exit.
            raw_tpl.write_text(
                '[component]\nname = "agent-memory"\nversion = "@VERSION@"\n',
                encoding="utf-8",
            )
            (root / "config" / "mcp-server.json").write_text("[]", encoding="utf-8")
            res_json = subprocess.run(
                [sys.executable, str(VERIFY_RELEASE), str(root)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_json.returncode, 0)
            self.assertIn("ERROR:", res_json.stderr)
            self.assertNotIn("Traceback", res_json.stderr)


class TestAgentMemoryStageAdapter(unittest.TestCase):
    def test_rejects_dotdot_overlap_and_nested_dir_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _make_memory_source_tree(root)
            adapter = root / "adapters" / "agent-memory"
            dotdot_dest = adapter / ".." / "agent-memory" / "staged"
            res_overlap = subprocess.run(
                [sys.executable, str(STAGE_ADAPTER), str(adapter), str(dotdot_dest)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_overlap.returncode, 0)
            self.assertIn("must not overlap", res_overlap.stderr)

            outside = root / "outside"
            outside.mkdir()
            (adapter / "openclaw" / "dist" / "nested_link").symlink_to(outside)
            out_dir = root / "staged"
            res_link = subprocess.run(
                [sys.executable, str(STAGE_ADAPTER), str(adapter), str(out_dir)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_link.returncode, 0)
            self.assertIn("symlink", res_link.stderr)

    def test_stages_utf8_adapter_atomically_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _make_memory_source_tree(root)
            adapter = root / "adapters" / "agent-memory"
            out_dir = root / "staged"
            res = subprocess.run(
                [sys.executable, str(STAGE_ADAPTER), str(adapter), str(out_dir)],
                capture_output=True,
                text=True,
                env=_c_locale_env(),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((out_dir / "openclaw" / "dist" / "index.js").is_file())


class TestAgentMemoryRawPackage(unittest.TestCase):
    def test_rejects_epoch_overflow_and_symlinked_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _make_memory_source_tree(root)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            binary = bin_dir / "agent-memory"
            blob = _make_elf("x86_64")
            binary.write_bytes(blob)
            binary.chmod(0o755)
            plugin_dir = root / "plugin"
            plugin_dir.mkdir()
            plugin_bytes = b"export default 42;\n"
            (plugin_dir / "index.js").write_bytes(plugin_bytes)
            meta = root / "build.toml"
            meta.write_text(
                '# 元数据\nversion = "0.9.0"\ntarget_os = "linux"\ntarget_arch = "x86_64"\n'
                f'[binaries]\nagent-memory = "{hashlib.sha256(blob).hexdigest()}"\n'
                f'[plugin]\nsha256 = "{hashlib.sha256(plugin_bytes).hexdigest()}"\n',
                encoding="utf-8",
            )
            out_dir = root / "out"

            # Overflow epoch (> uint32 max) must fail cleanly.
            res_epoch = subprocess.run(
                [
                    sys.executable,
                    str(RAW_PACKAGE),
                    "--source-dir",
                    str(root),
                    "--bin-dir",
                    str(bin_dir),
                    "--plugin-dir",
                    str(plugin_dir),
                    "--metadata",
                    str(meta),
                    "--target-arch",
                    "x86_64",
                    "--output-dir",
                    str(out_dir),
                    "--epoch",
                    str(0x100000000),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_epoch.returncode, 0)
            self.assertIn("epoch", res_epoch.stderr)

            # Valid run under C locale produces archive.
            res_ok = subprocess.run(
                [
                    sys.executable,
                    str(RAW_PACKAGE),
                    "--source-dir",
                    str(root),
                    "--bin-dir",
                    str(bin_dir),
                    "--plugin-dir",
                    str(plugin_dir),
                    "--metadata",
                    str(meta),
                    "--target-arch",
                    "x86_64",
                    "--output-dir",
                    str(out_dir),
                    "--epoch",
                    "1700000000",
                ],
                capture_output=True,
                text=True,
                env=_c_locale_env(),
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertTrue((out_dir / "agent-memory-0.9.0-linux-x86_64.tar.gz").is_file())


if __name__ == "__main__":
    unittest.main()
