"""Reject malformed raw packaging inputs before an archive is written."""

import hashlib
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGER = ROOT / "packaging/raw/package.py"


class RawPackagingInputs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.source = self.work / "source"
        self.source.mkdir()
        for name in ("packaging/anolisa", "config", "adapters"):
            shutil.copytree(ROOT / name, self.source / name,
                            ignore=shutil.ignore_patterns("node_modules", "dist", "coverage"))
        shutil.copytree(ROOT / "packaging/systemd", self.source / "packaging/systemd")
        shutil.copy2(ROOT / "Cargo.toml", self.source / "Cargo.toml")
        self.version = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
        self.bin = self.work / "private-bin"
        self.bin.mkdir()
        self.plugin = self.work / "private-plugin"
        self.plugin.mkdir()
        (self.plugin / "index.js").write_text("export default {};\n", encoding="utf-8")
        (self.plugin / "build-meta.json").write_text("{}", encoding="utf-8")
        self.metadata = self.work / "build.toml"
        self.contract = self.source / "packaging/anolisa/raw/component.toml.in"
        self.contract_text = self.contract.read_text(encoding="utf-8")
        self.output = self.work / "out"
        self.prepare("x86_64")

    def prepare(self, arch: str) -> None:
        blob = bytearray(64)
        blob[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", blob, 18, {"x86_64": 62, "aarch64": 183}[arch])
        (self.bin / "agent-memory").write_bytes(blob)
        (self.bin / "agent-memory").chmod(0o755)
        self.write_metadata(arch)

    def write_metadata(
        self,
        arch: str = "x86_64",
        *,
        binaries_table: bool = True,
        plugin_table: bool = True,
        extra: str = "",
    ) -> None:
        blob = (self.bin / "agent-memory").read_bytes()
        plugin_hash = hashlib.sha256((self.plugin / "index.js").read_bytes()).hexdigest()
        parts = [f'version = "{self.version}"\ntarget_os = "linux"\ntarget_arch = "{arch}"\n', extra]
        if binaries_table:
            parts.append(f'[binaries]\nagent-memory = "{hashlib.sha256(blob).hexdigest()}"\n')
        if plugin_table:
            parts.append(f'[plugin]\nsha256 = "{plugin_hash}"\n')
        self.metadata.write_text("".join(parts), encoding="utf-8")

    def run_package(self, arch: str = "x86_64") -> subprocess.CompletedProcess:
        args = [
            sys.executable, str(PACKAGER),
            "--source-dir", str(self.source), "--bin-dir", str(self.bin),
            "--plugin-dir", str(self.plugin), "--metadata", str(self.metadata),
            "--target-arch", arch, "--output-dir", str(self.output),
            "--epoch", "1700000000",
        ]
        return subprocess.run(args, capture_output=True, text=True)

    def assert_rejected(self, result: subprocess.CompletedProcess, message: str) -> None:
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(result.stderr.startswith("ERROR: "), result.stderr)
        self.assertIn(message, result.stderr)
        archives = list(self.output.glob("*.tar.gz")) if self.output.exists() else []
        self.assertEqual(archives, [])

    def test_non_table_metadata_sections_are_rejected(self) -> None:
        cases = (
            ("binaries string", dict(binaries_table=False, extra='binaries = "nope"\n'), "binaries"),
            ("binaries array", dict(binaries_table=False, extra='binaries = ["nope"]\n'), "binaries"),
            ("plugin string", dict(plugin_table=False, extra='plugin = "nope"\n'), "plugin"),
            ("plugin integer", dict(plugin_table=False, extra="plugin = 1\n"), "plugin"),
        )
        for label, kwargs, field in cases:
            with self.subTest(label=label):
                self.prepare("x86_64")
                self.write_metadata(**kwargs)
                self.assert_rejected(
                    self.run_package(), f"build metadata {field} must be a table"
                )

    def test_missing_metadata_sections_are_rejected(self) -> None:
        for label, kwargs, field in (
            ("missing binaries", dict(binaries_table=False), "binaries"),
            ("missing plugin", dict(plugin_table=False), "plugin"),
        ):
            with self.subTest(label=label):
                self.prepare("x86_64")
                self.write_metadata(**kwargs)
                self.assert_rejected(
                    self.run_package(), f"build metadata {field} must be a table"
                )

    def test_deeply_nested_metadata_is_rejected(self) -> None:
        for depth in (600, 1000):
            with self.subTest(depth=depth):
                self.prepare("x86_64")
                self.write_metadata(extra="nested = " + "[" * depth + "]" * depth + "\n")
                self.assert_rejected(self.run_package(), "build metadata is nested too deeply")

    def test_string_platform_values_are_rejected(self) -> None:
        cases = (
            ('os = ["linux"]', 'os = "linux"', "platform.os"),
            ('arch = ["x86_64", "aarch64"]', 'arch = "x86_64"', "platform.arch"),
            ('os = ["linux"]', "os = { linux = true }", "platform.os"),
            ('arch = ["x86_64", "aarch64"]', 'arch = ["x86_64", 1]', "platform.arch"),
        )
        for old, new, field in cases:
            with self.subTest(field=field, value=new):
                self.contract.write_text(self.contract_text.replace(old, new), encoding="utf-8")
                self.assert_rejected(
                    self.run_package(), f"raw contract {field} must be a list of strings"
                )

    def test_non_table_platform_is_rejected(self) -> None:
        for value in ('"linux"', '["linux"]'):
            with self.subTest(value=value):
                text = self.contract_text.replace(
                    '[component.platform]\nos = ["linux"]\narch = ["x86_64", "aarch64"]\n', ""
                ).replace(
                    '[component]\nname = "agent-memory"\n',
                    f'[component]\nname = "agent-memory"\nplatform = {value}\n',
                )
                self.contract.write_text(text, encoding="utf-8")
                self.assert_rejected(self.run_package(), "raw contract platform must be a table")

    def test_non_table_component_is_rejected(self) -> None:
        for value in ('"agent-memory"', "[]"):
            with self.subTest(value=value):
                self.contract.write_text(f"component = {value}\n", encoding="utf-8")
                self.assert_rejected(self.run_package(), "raw contract component must be a table")

    def test_deeply_nested_contract_is_rejected(self) -> None:
        self.contract.write_text(
            self.contract_text + "\nnested = " + "[" * 600 + "]" * 600 + "\n", encoding="utf-8"
        )
        self.assert_rejected(self.run_package(), "raw contract is nested too deeply")

    def test_valid_inputs_still_package(self) -> None:
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch):
                self.prepare(arch)
                result = self.run_package(arch)
                self.assertEqual(result.returncode, 0, result.stderr)
                archive = Path(result.stdout.strip())
                self.assertTrue(archive.is_file(), result.stdout)
                with tarfile.open(archive) as tar:
                    contract = tomllib.loads(
                        tar.extractfile("./.anolisa/component.toml").read().decode()
                    )
                platform = contract["component"]["platform"]
                self.assertEqual(platform["os"], ["linux"])
                self.assertEqual(platform["arch"], ["x86_64", "aarch64"])
                self.assertIn(arch, platform["arch"])

    def test_unsupported_target_still_reports_contract_error(self) -> None:
        cases = (
            ('arch = ["x86_64", "aarch64"]', 'arch = ["x86_64"]', "aarch64"),
            ('os = ["linux"]', 'os = ["darwin"]', "x86_64"),
        )
        for old, new, arch in cases:
            with self.subTest(arch=arch, value=new):
                self.prepare(arch)
                self.contract.write_text(self.contract_text.replace(old, new), encoding="utf-8")
                self.assert_rejected(self.run_package(arch), "raw contract does not support target")


if __name__ == "__main__":
    unittest.main()
