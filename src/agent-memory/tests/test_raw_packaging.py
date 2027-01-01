"""Exercise the raw package boundary without executing fixture ELF files."""

import hashlib
import json
import os
import runpy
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


class RawPackaging(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.source = self.work / "source"
        self.source.mkdir()
        for name in ("packaging/anolisa", "config", "adapters"):
            shutil.copytree(
                ROOT / name,
                self.source / name,
                ignore=shutil.ignore_patterns("node_modules", "dist", "coverage"),
            )
        shutil.copytree(ROOT / "packaging/systemd", self.source / "packaging/systemd")
        shutil.copy2(ROOT / "Cargo.toml", self.source / "Cargo.toml")
        self.version = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"]
        self.bin = self.work / "private-bin"
        self.bin.mkdir()
        self.plugin = self.work / "private-plugin"
        self.plugin.mkdir()
        (self.plugin / "index.js").write_text("export default {};\n")
        (self.plugin / "build-meta.json").write_text("{}")
        self.metadata = self.work / "build.toml"
        self.prepare("x86_64")

    def prepare(self, arch: str) -> None:
        blob = bytearray(64)
        blob[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", blob, 18, {"x86_64": 62, "aarch64": 183}[arch])
        (self.bin / "agent-memory").write_bytes(blob)
        (self.bin / "agent-memory").chmod(0o755)
        plugin_hash = hashlib.sha256((self.plugin / "index.js").read_bytes()).hexdigest()
        self.metadata.write_text(
            f'version = "{self.version}"\ntarget_os = "linux"\ntarget_arch = "{arch}"\n'
            f'[binaries]\nagent-memory = "{hashlib.sha256(blob).hexdigest()}"\n'
            f'[plugin]\nsha256 = "{plugin_hash}"\n'
        )

    def run_package(
        self, arch: str = "x86_64", success: bool = True
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [
                sys.executable,
                # Catch implicit encodings in package.py even on UTF-8 hosts.
                "-X",
                "warn_default_encoding",
                "-W",
                "error::EncodingWarning:__main__",
                str(PACKAGER),
                "--source-dir",
                str(self.source),
                "--bin-dir",
                str(self.bin),
                "--plugin-dir",
                str(self.plugin),
                "--metadata",
                str(self.metadata),
                "--target-arch",
                arch,
                "--output-dir",
                str(self.work / "out"),
                "--epoch",
                "1700000000",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result

    def test_architectures_layout_and_reproducibility(self) -> None:
        for arch in ("x86_64", "aarch64"):
            self.prepare(arch)
            archive = Path(self.run_package(arch).stdout.strip())
            first = archive.read_bytes()
            self.run_package(arch)
            self.assertEqual(first, archive.read_bytes())
            with tarfile.open(archive) as tar:
                files = {
                    m.name.removeprefix("./"): tar.extractfile(m).read() for m in tar if m.isfile()
                }
                self.assertEqual(len(files), 12)
                self.assertEqual(
                    files["bin/agent-memory"], (self.bin / "agent-memory").read_bytes()
                )
                self.assertEqual(
                    files["adapters/agent-memory/openclaw/dist/index.js"],
                    (self.plugin / "index.js").read_bytes(),
                )
                contract = tomllib.loads(files[".anolisa/component.toml"].decode())
                self.assertEqual(contract["component"]["version"], self.version)
                self.assertIn(arch, contract["component"]["platform"]["arch"])
                self.assertFalse(contract["component"]["services"][0]["start"])
                unit_path = "share/anolisa/agent-memory/anolisa-memory@.service"
                unit = files[unit_path].decode()
                self.assertEqual(
                    unit,
                    (self.source / "packaging/systemd/anolisa-memory@.service.in").read_text(),
                )
                self.assertIn("ExecStart={bindir}/agent-memory serve", unit)
                self.assertIn("-/run/anolisa", unit.split())
                self.assertNotIn("ExecStart=/usr/bin/agent-memory", unit)
                unit_mapping = next(
                    item
                    for item in contract["component"]["layout"]["files"]
                    if item.get("source") == unit_path
                )
                self.assertEqual(unit_mapping["target"], "{userunitdir}/anolisa-memory@.service")
                self.assertEqual(unit_mapping["render"], "anolisa-paths-v1")
                minimum = contract["component"]["contract"]["min_anolisa_version"]
                self.assertGreaterEqual(tuple(map(int, minimum.split("."))), (0, 3, 20))
                mcp_path = "share/anolisa/mcp-servers/agent-memory.json"
                mcp = json.loads(files[mcp_path])
                self.assertEqual(mcp["command"], "{bindir}/agent-memory")
                source_mcp = json.loads((self.source / "config/mcp-server.json").read_bytes())
                self.assertEqual(source_mcp["command"], "/usr/bin/agent-memory")
                self.assertEqual(mcp["description"], source_mcp["description"])
                mcp_mapping = next(
                    item for item in contract["component"]["layout"]["files"]
                    if item.get("source") == mcp_path
                )
                self.assertEqual(mcp_mapping["render"], "anolisa-json-command-v1")
                for item in tar.getmembers():
                    self.assertEqual((item.uid, item.gid, item.mtime), (0, 0, 1700000000))
                    executable = item.name.endswith(".sh") or item.name == "./bin/agent-memory"
                    self.assertEqual(item.mode, 0o755 if item.isdir() or executable else 0o644)

    def test_missing_and_stale_metadata(self) -> None:
        self.metadata.unlink()
        self.run_package(success=False)
        self.prepare("x86_64")
        self.metadata.write_text(self.metadata.read_text().replace(self.version, "0.0.0"))
        self.assertIn("version", self.run_package(success=False).stderr)

    def test_tampered_binary_and_plugin(self) -> None:
        with (self.bin / "agent-memory").open("ab") as stream:
            stream.write(b"replacement")
        self.assertIn("hash", self.run_package(success=False).stderr)
        self.prepare("x86_64")
        (self.plugin / "index.js").write_text("replacement")
        self.assertIn("plugin hash", self.run_package(success=False).stderr)

    def test_missing_outputs(self) -> None:
        (self.bin / "agent-memory").unlink()
        self.run_package(success=False)
        self.prepare("x86_64")
        (self.plugin / "index.js").unlink()
        self.run_package(success=False)

    def test_wrong_architecture(self) -> None:
        self.assertIn("architecture", self.run_package("aarch64", success=False).stderr)
        self.run_package("riscv64", success=False)

    def test_verify_release_in_ascii_locale(self) -> None:
        cargo = self.source / "Cargo.toml"
        cargo.write_bytes(cargo.read_bytes() + "\n# révision\n".encode("utf-8"))
        result = subprocess.run(
            [sys.executable, PACKAGER.with_name("verify-release.py"), self.source],
            env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), self.version.encode())

    def test_invalid_release_inputs_fail_through_packager(self) -> None:
        verify = runpy.run_path(str(PACKAGER))["release"].verify
        lock = "adapters/agent-memory/openclaw/package-lock.json"
        for relative, content in (
            ("Cargo.toml", "package = []"),
            ("Cargo.toml", 'x = ' + '[' * 5000 + ']' * 5000),
            ("config/mcp-server.json", "null"),
            ("config/mcp-server.json", "[" * 20000 + "]" * 20000),
            (lock, json.dumps({"version": self.version, "packages": []})),
            (lock, json.dumps({"version": self.version, "packages": {"": None}})),
            ("packaging/anolisa/raw/component.toml.in", "component = 1"),
        ):
            with self.subTest(file=relative, size=len(content)):
                path = self.source / relative
                original = path.read_bytes()
                try:
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        verify(self.source)
                    error = self.run_package(success=False).stderr
                    self.assertIn("ERROR:", error)
                    self.assertNotIn("Traceback", error)
                finally:
                    path.write_bytes(original)

    def test_malformed_metadata_sections_fail_cleanly(self) -> None:
        original = self.metadata.read_text(encoding="utf-8")
        identity = original.split("[binaries]", 1)[0]
        binary_hash = hashlib.sha256((self.bin / "agent-memory").read_bytes()).hexdigest()
        plugin_hash = hashlib.sha256((self.plugin / "index.js").read_bytes()).hexdigest()
        cases = [
            (
                identity + f'binaries = "nope"\n[plugin]\nsha256 = "{plugin_hash}"\n',
                "build metadata binaries must be a table",
            ),
            (
                identity
                + f'[binaries]\nagent-memory = "{binary_hash}"\nplugin = "nope"\n',
                "build metadata plugin must be a table",
            ),
            (
                identity + "nested = " + "[" * 5000 + "]" * 5000 + "\n",
                "cannot read build metadata",
            ),
        ]
        for text, expected in cases:
            with self.subTest(expected=expected):
                self.metadata.write_text(text, encoding="utf-8")
                error = self.run_package(success=False).stderr
                self.assertIn("ERROR:", error)
                self.assertIn(expected, error)
                self.assertNotIn("Traceback", error)
                self.assertEqual(list((self.work / "out").glob("*.tar.gz")), [])

    def test_malformed_contract_platform_fails_cleanly(self) -> None:
        contract_path = self.source / "packaging/anolisa/raw/component.toml.in"
        original = contract_path.read_text(encoding="utf-8")
        cases = [
            (
                original.replace('os = ["linux"]', 'os = "linux"'),
                "raw contract platform os and arch must be lists of strings",
            ),
            (
                original.replace('arch = ["x86_64", "aarch64"]', 'arch = "x86_64"'),
                "raw contract platform os and arch must be lists of strings",
            ),
            (
                original.replace('arch = ["x86_64", "aarch64"]', 'arch = ["x86_64", 1]'),
                "raw contract platform os and arch must be lists of strings",
            ),
        ]
        for text, expected in cases:
            with self.subTest(expected=expected):
                contract_path.write_text(text, encoding="utf-8")
                error = self.run_package(success=False).stderr
                self.assertIn("ERROR:", error)
                self.assertIn(expected, error)
                self.assertNotIn("Traceback", error)
                self.assertEqual(list((self.work / "out").glob("*.tar.gz")), [])
        contract_path.write_text(original, encoding="utf-8")

    def test_reject_unsafe_version_before_comparison(self) -> None:
        verify = runpy.run_path(str(PACKAGER))["release"].verify
        for version in (123, "", " ", "1 2", "1\x7f", '1"', "1\\", "1/2", "1&2"):
            with self.subTest(version=version):
                (self.source / "Cargo.toml").write_text(
                    f'[package]\nname = "agent-memory"\nversion = {json.dumps(version)}\n',
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "invalid Cargo version"):
                    verify(self.source)

    def test_contract_requires_version_placeholder_in_component(self) -> None:
        for kind in ("raw", "rpm"):
            with self.subTest(kind=kind):
                path = self.source / f"packaging/anolisa/{kind}/component.toml.in"
                original = path.read_bytes()
                try:
                    path.write_bytes(original.replace(b"@VERSION@", self.version.encode()) + b"\n# @VERSION@\n")
                    self.assertIn("@VERSION@", self.run_package(success=False).stderr)
                finally:
                    path.write_bytes(original)

    def test_version_drift_fails_without_repair(self) -> None:
        path = self.source / "config/mcp-server.json"
        data = json.loads(path.read_text())
        data["version"] = "0.0.0"
        path.write_text(json.dumps(data))
        self.assertIn("version", self.run_package(success=False).stderr)
        self.assertEqual(json.loads(path.read_text())["version"], "0.0.0")

    def test_ascii_locale_uses_utf8_reads(self) -> None:
        env = dict(
            os.environ,
            LC_ALL="C",
            LANG="C",
            PYTHONUTF8="0",
            PYTHONCOERCECLOCALE="0",
        )
        result = subprocess.run(
            [
                sys.executable,
                str(PACKAGER),
                "--source-dir",
                str(self.source),
                "--bin-dir",
                str(self.bin),
                "--plugin-dir",
                str(self.plugin),
                "--metadata",
                str(self.metadata),
                "--target-arch",
                "x86_64",
                "--output-dir",
                str(self.work / "out-ascii"),
                "--epoch",
                "1700000000",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-memory", Path(result.stdout.strip()).name)

    def test_shared_output_is_not_used(self) -> None:
        shared = self.source / "target/release"
        shared.mkdir(parents=True)
        (shared / "agent-memory").write_text("stale host binary")
        self.run_package()
        (self.bin / "agent-memory").unlink()
        self.run_package(success=False)


if __name__ == "__main__":
    unittest.main()
