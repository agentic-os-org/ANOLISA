#!/usr/bin/env python3
"""Run wheel recipes with local builders and a prebuilt CLI fixture."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "posix" and shutil.which("make"), "requires POSIX Make")
class PythonWheelPackagingTests(unittest.TestCase):
    def run_recipe(
        self, target: str, directory: str, fail: bool = False,
        binary_name: str = "prebuilt-cli",
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / directory
            source.mkdir()
            shutil.copy2(ROOT / "Makefile", source)
            shutil.copytree(ROOT / "packaging", source / "packaging")
            (source / "Cargo.toml").write_text(
                '[workspace.package]\nversion = "1.2.3"\n'
            )
            for package in ("tokenless", "agentscope"):
                (source / "python" / package).mkdir(parents=True)
            (source / "python/agentscope/pyproject.toml.in").write_text(
                '[project]\nname = "anolisa-tokenless-agentscope"\n'
                'version = "@VERSION@"\n'
            )
            binary = source / binary_name
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            commands = base / "bin"
            commands.mkdir()
            (commands / "just").write_text("#!/bin/sh\nexit 0\n")
            (commands / "just").chmod(0o755)
            builder = commands / "builder"
            builder.write_text(
                '#!/usr/bin/env python3\n'
                'import os, pathlib, sys\n'
                'args = sys.argv[1:]\n'
                'option = "--out" if "--out" in args else "--outdir"\n'
                'out = pathlib.Path(args[args.index(option) + 1])\n'
                'assert out == pathlib.Path(os.environ["EXPECTED_WHEELS"])\n'
                'if option == "--out":\n'
                '    binary = pathlib.Path("python/anolisa_tokenless/_bin/tokenless")\n'
                '    assert binary.is_file()\n'
                'if os.environ.get("FAIL_BUILDER") == "1":\n'
                '    sys.exit(9)\n'
                '(out / "built.whl").write_text("wheel fixture")\n'
            )
            builder.chmod(0o755)
            wheels = source / "target/wheels"
            wheels.mkdir(parents=True)
            old_name = (
                "anolisa_tokenless_agentscope-old.whl"
                if target == "agentscope-wheel" else "anolisa_tokenless-old.whl"
            )
            old = wheels / old_name
            old.write_text("old wheel")
            env = {
                **os.environ, "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
                "EXPECTED_WHEELS": str(wheels), "FAIL_BUILDER": "1" if fail else "0",
            }
            result = subprocess.run(
                ["make", target, f"PYTHON_TOKENLESS_BINARY={binary}",
                 f"MATURIN={builder}", f"PYPROJECT_BUILD={builder}"],
                cwd=source, env=env, text=True, capture_output=True,
            )
            if fail:
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("Error 9", result.stderr)
            else:
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((wheels / "built.whl").read_text(), "wheel fixture")
            self.assertFalse(old.exists())
            staged = source / "python/tokenless/python/anolisa_tokenless/_bin/tokenless"
            self.assertFalse(staged.exists())

    def test_runtime_wheel_in_checkout_with_spaces(self) -> None:
        self.run_recipe("python-wheel", "checkout with spaces")

    def test_agentscope_wheel_in_checkout_with_spaces(self) -> None:
        self.run_recipe("agentscope-wheel", "checkout with spaces")

    def test_failed_runtime_builder_cleans_staged_binary(self) -> None:
        self.run_recipe("python-wheel", "checkout with spaces", fail=True)

    def test_existing_plain_checkout(self) -> None:
        self.run_recipe("python-wheel", "checkout")

    def test_prebuilt_binary_path_with_spaces(self) -> None:
        self.run_recipe("python-wheel", "checkout", binary_name="prebuilt CLI")


if __name__ == "__main__":
    unittest.main()
