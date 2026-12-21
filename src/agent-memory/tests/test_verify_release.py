#!/usr/bin/env python3
"""Unit and CLI regression tests for agent-memory/packaging/raw/verify-release.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging/raw/verify-release.py"
PACKAGER = ROOT / "packaging/raw/package.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module("verify_release_mod", SCRIPT)


class VerifyReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source"
        self.source.mkdir()
        shutil.copy2(ROOT / "Cargo.toml", self.source / "Cargo.toml")
        shutil.copy2(ROOT / "LICENSE", self.source / "LICENSE")
        for name in ("packaging/anolisa", "packaging/systemd", "config", "adapters"):
            shutil.copytree(
                ROOT / name,
                self.source / name,
                ignore=shutil.ignore_patterns("node_modules", "dist", "coverage"),
            )
        self.version = tomllib.loads(
            (self.source / "Cargo.toml").read_text(encoding="utf-8")
        )["package"]["version"]

    def run_cli(
        self, source: Path | None = None, *, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-X", "utf8=0", str(SCRIPT), str(source or self.source)],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=60,
        )

    def _run_packager_cli(
        self, *, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        work = Path(self.tmp.name) / "pkg_work"
        bin_dir = work / "bin"
        plugin_dir = work / "plugin"
        out_dir = work / "out"
        bin_dir.mkdir(parents=True, exist_ok=True)
        plugin_dir.mkdir(parents=True, exist_ok=True)
        fake_elf = bytearray(64)
        fake_elf[0:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", fake_elf, 18, 62)
        binary = bin_dir / "agent-memory"
        binary.write_bytes(bytes(fake_elf))
        binary.chmod(0o755)
        plugin_js = plugin_dir / "index.js"
        plugin_js.write_text("export {};\n", encoding="utf-8")
        metadata = work / "metadata.toml"
        metadata.write_text(
            "# 构建元数据 — €\n"
            f'version = "{self.version}"\n'
            'target_os = "linux"\n'
            'target_arch = "x86_64"\n'
            "[binaries]\n"
            f'"agent-memory" = "{hashlib.sha256(bytes(fake_elf)).hexdigest()}"\n'
            "[plugin]\n"
            f'sha256 = "{hashlib.sha256(plugin_js.read_bytes()).hexdigest()}"\n',
            encoding="utf-8",
        )
        run_env = dict(os.environ if env is None else env)
        run_env.pop("AWPRJ", None)
        return subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8=0",
                str(PACKAGER),
                "--source-dir",
                str(self.source),
                "--bin-dir",
                str(bin_dir),
                "--plugin-dir",
                str(plugin_dir),
                "--metadata",
                str(metadata),
                "--target-arch",
                "x86_64",
                "--output-dir",
                str(out_dir),
                "--epoch",
                "1700000000",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=run_env,
            timeout=60,
        )

    def test_real_repository_verifies_cleanly(self) -> None:
        self.assertEqual(MOD.verify(ROOT), self.version)
        proc = self.run_cli(ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), self.version)

    def test_utf8_manifests_contracts_and_packager_pass_under_non_utf8_locale(
        self,
    ) -> None:
        cargo = self.source / "Cargo.toml"
        cargo.write_text(
            "# 记忆服务 — €\n" + cargo.read_text(encoding="utf-8"), encoding="utf-8"
        )
        for rel in (
            "adapters/agent-memory/manifest.json",
            "adapters/agent-memory/openclaw/package.json",
            "adapters/agent-memory/openclaw/openclaw.plugin.json",
            "config/mcp-server.json",
            "adapters/agent-memory/openclaw/package-lock.json",
        ):
            path = self.source / rel
            data = json.loads(path.read_text(encoding="utf-8"))
            data["_note"] = "中文说明 €"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for kind in ("rpm", "raw"):
            tpl = self.source / "packaging/anolisa" / kind / "component.toml.in"
            tpl.write_text(
                "# 契约模板 — €\n" + tpl.read_text(encoding="utf-8"), encoding="utf-8"
            )

        env = {
            **os.environ,
            "PYTHONUTF8": "0",
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONCOERCECLOCALE": "0",
        }
        env.pop("AWPRJ", None)
        proc = self.run_cli(env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), self.version)

        # End-to-end raw/package.py check with non-ASCII UTF-8 metadata, contract, and MCP JSON
        # Keep openclaw/package.json ASCII-escaped (read by separate stage-adapter.py)
        pkg_json = self.source / "adapters/agent-memory/openclaw/package.json"
        pkg_json.write_text(
            json.dumps(
                json.loads(pkg_json.read_text(encoding="utf-8")), ensure_ascii=True
            ),
            encoding="utf-8",
        )
        pkg_proc = self._run_packager_cli(env=env)
        self.assertEqual(pkg_proc.returncode, 0, pkg_proc.stderr)
        self.assertTrue(Path(pkg_proc.stdout.strip()).is_file())

    def test_rejects_malformed_cargo_package_and_invalid_versions(self) -> None:
        cargo = self.source / "Cargo.toml"
        original_cargo = cargo.read_text(encoding="utf-8")
        cases = (
            (
                'package = "not-a-table"\n',
                r"Cargo\.toml \[package\]: expected a mapping",
            ),
            (
                f'[package]\nname = "other"\nversion = "{self.version}"\n',
                "expected agent-memory Cargo package",
            ),
            ('[package]\nname = "agent-memory"\nversion = ""\n', "valid version"),
            (
                f'[package]\nname = "agent-memory"\nversion = " {self.version} "\n',
                "valid version",
            ),
            (
                '[package]\nname = "agent-memory"\nversion = "0.1.0 0.2.0"\n',
                "valid version",
            ),
            (
                '[package]\nname = "agent-memory"\nversion = "0.1.0\\u007f"\n',
                "valid version",
            ),
            ('[package]\nname = "agent-memory"\nversion = 123\n', "valid version"),
            (
                '[package]\nname = "agent-memory"\nversion = "1.0\\"bad"\n',
                "valid version",
            ),
            (
                '[package]\nname = "agent-memory"\nversion = "@VERSION@"\n',
                "valid version",
            ),
            ("[package\n", "."),
        )
        for content, expected in cases:
            with self.subTest(expected=expected, content=content[:32]):
                cargo.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, expected):
                    MOD.verify(self.source)
                proc = self.run_cli()
                self.assertEqual(proc.returncode, 1)
                self.assertIn("ERROR:", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        cargo.write_text(original_cargo, encoding="utf-8")

        # Literal '@VERSION@' across Cargo and all JSON manifests must still be rejected
        cargo.write_text(
            '[package]\nname = "agent-memory"\nversion = "@VERSION@"\n',
            encoding="utf-8",
        )
        for rel in (
            "adapters/agent-memory/manifest.json",
            "adapters/agent-memory/openclaw/package.json",
            "adapters/agent-memory/openclaw/openclaw.plugin.json",
            "config/mcp-server.json",
        ):
            path = self.source / rel
            data = json.loads(path.read_text(encoding="utf-8"))
            data["version"] = "@VERSION@"
            path.write_text(json.dumps(data), encoding="utf-8")
        lock_path = self.source / "adapters/agent-memory/openclaw/package-lock.json"
        lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
        lock_data["version"] = "@VERSION@"
        lock_data["packages"][""]["version"] = "@VERSION@"
        lock_path.write_text(json.dumps(lock_data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "valid version"):
            MOD.verify(self.source)

    def test_rejects_malformed_deep_and_corrupt_json_toml_and_lockfile_shapes(
        self,
    ) -> None:
        packager = _load_module("raw_package_mod", PACKAGER)
        manifest = self.source / "adapters/agent-memory/manifest.json"
        original_manifest = manifest.read_text(encoding="utf-8")
        deep_json = ("[" * 5000 + "]" * 5000).encode("ascii")
        for raw, pattern in (
            (b"[]", "expected a mapping"),
            (b"{not-json", "."),
            (b"\xff\xfe", "."),
            (deep_json, r"expected a mapping|JSON nesting depth exceeded"),
        ):
            with self.subTest(pattern=pattern, size=len(raw)):
                manifest.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, pattern):
                    MOD.verify(self.source)
                proc = self.run_cli()
                self.assertEqual(proc.returncode, 1)
                self.assertIn("ERROR:", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        manifest.write_text(original_manifest, encoding="utf-8")

        # Deterministic RecursionError guard checks (independent of CPython scanner depth)
        with (
            mock.patch.object(
                MOD.json,
                "loads",
                side_effect=RecursionError("maximum recursion depth exceeded"),
            ),
            self.assertRaisesRegex(ValueError, "JSON nesting depth exceeded"),
        ):
            MOD.verify(self.source)

        # Cover all three tomllib.loads sites deterministically (Cargo.toml, raw template, substituted template)
        orig_toml_loads = MOD.tomllib.loads
        for fail_on_call in (1, 2, 3):
            calls = 0

            def fail_nth(text: str, *, _target: int = fail_on_call):
                nonlocal calls
                calls += 1
                if calls == _target:
                    raise RecursionError("maximum recursion depth exceeded")
                return orig_toml_loads(text)

            with (
                self.subTest(toml_loads_call=fail_on_call),
                mock.patch.object(MOD.tomllib, "loads", side_effect=fail_nth),
                self.assertRaisesRegex(ValueError, "TOML nesting depth exceeded"),
            ):
                MOD.verify(self.source)

        # Deeply nested TOML inline array in Cargo.toml and both component.toml.in templates
        deep_toml_line = "\narr = " + ("[" * 5000) + ("]" * 5000) + "\n"
        for rel in (
            "Cargo.toml",
            "packaging/anolisa/rpm/component.toml.in",
            "packaging/anolisa/raw/component.toml.in",
        ):
            target = self.source / rel
            original = target.read_text(encoding="utf-8")
            try:
                with self.subTest(deep_toml=rel):
                    target.write_text(original + deep_toml_line, encoding="utf-8")
                    with self.assertRaisesRegex(
                        ValueError, r"TOML nesting depth exceeded|Invalid"
                    ):
                        MOD.verify(self.source)
                    proc = self.run_cli()
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn("ERROR:", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    with self.assertRaises((OSError, ValueError, KeyError)):
                        packager.release.verify(self.source)
                    pkg_proc = self._run_packager_cli()
                    self.assertEqual(pkg_proc.returncode, 1)
                    self.assertIn("ERROR:", pkg_proc.stderr)
                    self.assertNotIn("Traceback", pkg_proc.stderr)
            finally:
                target.write_text(original, encoding="utf-8")

        # Verify raw/package.py caller exception contract (OSError, ValueError, KeyError)
        for bad_payload in (b"[]", deep_json):
            with self.subTest(caller_payload_len=len(bad_payload)):
                manifest.write_bytes(bad_payload)
                with self.assertRaises((OSError, ValueError, KeyError)):
                    packager.release.verify(self.source)
        manifest.write_text(original_manifest, encoding="utf-8")

        # Malformed lockfile shapes and drift
        lock_path = self.source / "adapters/agent-memory/openclaw/package-lock.json"
        for payload, pattern in (
            ("null", "expected a mapping"),
            (
                json.dumps({"version": self.version, "packages": []}),
                "plugin lockfile packages: expected a mapping",
            ),
            (
                json.dumps({"version": self.version, "packages": {"": "bad"}}),
                'plugin lockfile packages\\[""\\]: expected a mapping',
            ),
            (
                json.dumps(
                    {"version": "0.0.0", "packages": {"": {"version": self.version}}}
                ),
                "plugin lockfile version does not match Cargo",
            ),
            (
                json.dumps(
                    {"version": self.version, "packages": {"": {"version": "0.0.0"}}}
                ),
                "plugin lockfile version does not match Cargo",
            ),
        ):
            with self.subTest(pattern=pattern):
                lock_path.write_text(payload, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, pattern):
                    MOD.verify(self.source)

    def test_rejects_version_drift_placeholder_bypass_and_bad_contracts(self) -> None:
        # Manifest version drift
        mcp = self.source / "config/mcp-server.json"
        original_mcp = mcp.read_text(encoding="utf-8")
        data = json.loads(original_mcp)
        data["version"] = "0.0.0"
        mcp.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "does not match Cargo"):
            MOD.verify(self.source)
        mcp.write_text(original_mcp, encoding="utf-8")

        # Parameterize across both rpm and raw contract templates
        for kind in ("rpm", "raw"):
            tpl = self.source / "packaging/anolisa" / kind / "component.toml.in"
            original_tpl = tpl.read_text(encoding="utf-8")
            try:
                # 1. Hardcoded version without @VERSION@
                with self.subTest(kind=kind, case="missing-placeholder"):
                    tpl.write_text(
                        original_tpl.replace("@VERSION@", self.version),
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(
                        ValueError, "must use @VERSION@ placeholder"
                    ):
                        MOD.verify(self.source)

                # 2. Comment-only @VERSION@ with hardcoded matching [component].version
                with self.subTest(kind=kind, case="comment-bypass"):
                    tpl.write_text(
                        "# comment mentioning @VERSION@\n"
                        + original_tpl.replace("@VERSION@", self.version),
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(
                        ValueError, "must use @VERSION@ placeholder"
                    ):
                        MOD.verify(self.source)

                # 3. Malformed [component] section
                with self.subTest(kind=kind, case="non-table-component"):
                    tpl.write_text(
                        '# @VERSION@\ncomponent = "not-a-table"\n', encoding="utf-8"
                    )
                    with self.assertRaisesRegex(ValueError, "expected a mapping"):
                        MOD.verify(self.source)

                # 4. Wrong component name in contract
                with self.subTest(kind=kind, case="wrong-name"):
                    tpl.write_text(
                        '[component]\nname = "wrong"\nversion = "@VERSION@"\n',
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(
                        ValueError, "component identity does not match"
                    ):
                        MOD.verify(self.source)
            finally:
                tpl.write_text(original_tpl, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
