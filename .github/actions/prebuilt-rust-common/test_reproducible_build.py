#!/usr/bin/env python3
"""Regression tests for reproducible Rust build environment setup."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


spec = importlib.util.spec_from_file_location(
    "reproducible_build", Path(__file__).with_name("reproducible-build.py")
)
assert spec is not None and spec.loader is not None
reproducible_build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reproducible_build)


class ReproducibleBuildTests(unittest.TestCase):
    def test_cargo_home_remap_precedes_specific_registry_remap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cargo_home = root / "cargo"
            source_id = "index.crates.io-first"
            (cargo_home / "registry" / "src" / source_id).mkdir(parents=True)

            with mock.patch.object(reproducible_build, "rust_sysroot", return_value=Path("/rust")):
                env = reproducible_build.reproducible_environment(
                    root, "0", {"CARGO_HOME": str(cargo_home)}
                )

            flags = env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
            cargo_flag = f"--remap-path-prefix={cargo_home.resolve()}=/cargo"
            registry_flag = (
                f"--remap-path-prefix={cargo_home.resolve() / 'registry' / 'src' / source_id}"
                "=/cargo/registry/src/canonical"
            )
            self.assertIn(cargo_flag, flags)
            self.assertIn(registry_flag, flags)
            self.assertLess(flags.index(cargo_flag), flags.index(registry_flag))


if __name__ == "__main__":
    unittest.main()
