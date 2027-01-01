"""Regression tests for SemVer validation in cosh-ng verify-release.py."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

_COMPONENT = Path(__file__).resolve().parents[1]
_SCRIPT = _COMPONENT / "packaging" / "raw" / "verify-release.py"
_REQUIRED_SOURCES = (
    "bin/cosh-cli",
    "bin/cosh",
    "libexec/anolisa/cosh-ng/cosh-core",
    "libexec/anolisa/cosh-ng/cosh-shell",
    "libexec/anolisa/cosh-ng/resources.conf",
    "share/doc/cosh-ng/LICENSE",
    "share/doc/cosh-ng/README.md",
)
_VALID_VERSIONS = (
    "0.7.1",
    "1.2.3-alpha",
    "1.2.3-alpha.1",
    "1.2.3-0.3.7",
    "1.2.3-rc.1+build.01",
    "1.2.3+001",
    "1.2.3+build-1",
)
_INVALID_VERSIONS = (
    "",
    "1",
    "1.2",
    "1.2.3.4",
    "01.2.3",
    "1.02.3",
    "1.2.03",
    "1.2.3-",
    "1.2.3+",
    "1.2.3-..",
    "1.2.3+..",
    "1.2.3-01",
    "1.2.3-alpha.01",
    "1.2.3-alpha..1",
    "1.2.3+build..1",
    "1.2.3+build+extra",
    "1.2.3-alpha_1",
    "1.1\u0662.3",
    "v1.2.3",
    123,
    None,
)


def _load() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("cosh_verify_release", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _fixture(
    tmp_path: Path, version: object = "0.7.1", minimum: object = "0.2.17"
) -> tuple[Path, Path]:
    root = tmp_path / "source"
    (root / "crates/cosh-core").mkdir(parents=True)
    (root / "Cargo.toml").write_text(
        f'[workspace]\nmembers = ["crates/cosh-core"]\n'
        f'[workspace.package]\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "crates/cosh-core/Cargo.toml").write_text(
        '[package]\nname = "cosh-core"\nversion = "0.7.1"\n', encoding="utf-8"
    )
    (root / "Cargo.lock").write_text(
        f'[[package]]\nname = "cosh-core"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    contract = tmp_path / "component.toml"
    sources = ",\n".join(
        f'{{ source = "{source}", target = "/{source}" }}'
        for source in _REQUIRED_SOURCES
    )
    contract.write_text(
        '[component]\nname = "cosh-ng"\n'
        f'version = "{version}"\n'
        f'[component.contract]\nmin_anolisa_version = "{minimum}"\n'
        '[component.platform]\nos = ["linux"]\narch = ["x86_64"]\n'
        f'[component.layout]\nfiles = [\n{sources}]\n',
        encoding="utf-8",
    )
    return root, contract


class SemVerValidationTests(unittest.TestCase):
    def test_accepts_valid_versions(self) -> None:
        module = _load()
        for version in _VALID_VERSIONS:
            with self.subTest(version=version):
                self.assertTrue(module.is_semver(version))

    def test_rejects_malformed_versions(self) -> None:
        module = _load()
        for version in _INVALID_VERSIONS:
            with self.subTest(version=version):
                self.assertFalse(module.is_semver(version))

    def test_verify_release_rejects_malformed_workspace_version(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root, contract = _fixture(Path(tmp), version="01.2.3")
            with self.assertRaises(SystemExit) as error:
                module.verify_release(root, contract, "linux", "x86_64")
            self.assertIn("has no valid workspace version", str(error.exception))

    def test_verify_release_rejects_numeric_prerelease_leading_zero(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root, contract = _fixture(Path(tmp), version="1.2.3-01")
            with self.assertRaises(SystemExit) as error:
                module.verify_release(root, contract, "linux", "x86_64")
            self.assertIn("has no valid workspace version", str(error.exception))

    def test_verify_release_rejects_non_string_workspace_version(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            (root / "crates/cosh-core").mkdir(parents=True)
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["crates/cosh-core"]\n'
                "[workspace.package]\nversion = 7\n",
                encoding="utf-8",
            )
            (root / "crates/cosh-core/Cargo.toml").write_text(
                '[package]\nname = "cosh-core"\nversion = "0.7.1"\n',
                encoding="utf-8",
            )
            (root / "Cargo.lock").write_text(
                '[[package]]\nname = "cosh-core"\nversion = "0.7.1"\n',
                encoding="utf-8",
            )
            contract = Path(tmp) / "component.toml"
            contract.write_text(
                '[component]\nname = "cosh-ng"\nversion = "0.7.1"\n'
                '[component.contract]\nmin_anolisa_version = "0.2.17"\n'
                '[component.platform]\nos = ["linux"]\narch = ["x86_64"]\n'
                "[component.layout]\nfiles = []\n",
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as error:
                module.verify_release(root, contract, "linux", "x86_64")
            self.assertIn("has no valid workspace version", str(error.exception))

    def test_verify_release_rejects_malformed_minimum_version(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root, contract = _fixture(Path(tmp), minimum="0.2.17-01")
            with self.assertRaises(SystemExit) as error:
                module.verify_release(root, contract, "linux", "x86_64")
            self.assertIn(
                "no valid component.contract.min_anolisa_version",
                str(error.exception),
            )

    def test_verify_release_accepts_valid_release(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root, contract = _fixture(Path(tmp), version="0.7.1", minimum="0.2.17")
            self.assertEqual(
                module.verify_release(root, contract, "linux", "x86_64"),
                "0.7.1",
            )


if __name__ == "__main__":
    unittest.main()
