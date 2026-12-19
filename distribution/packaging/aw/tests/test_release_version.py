"""Read release versions on every interpreter the build environment admits."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release_version as relver
import sdk_candidate


class TableVersion(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def manifest(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_reads_package_and_project_tables_without_tomllib(self) -> None:
        cargo = self.manifest(
            "Cargo.toml", '[package]\nname = "aw"\nversion = "0.2.4"\nedition = "2021"\n'
        )
        project = self.manifest(
            "pyproject.toml",
            '[build-system]\nrequires = ["setuptools"]\n\n'
            '[project]\nname = "anolisa-aw"\nversion = "0.2.4"\n',
        )
        with mock.patch.object(relver, "tomllib", None):
            self.assertEqual(relver.table_version(cargo, "package"), "0.2.4")
            self.assertEqual(relver.table_version(project, "project"), "0.2.4")

    def test_a_missing_table_names_the_manifest(self) -> None:
        manifest = self.manifest("Cargo.toml", "[workspace]\nmembers = []\n")
        with mock.patch.object(relver, "tomllib", None):
            with self.assertRaisesRegex(ValueError, "Cargo.toml: no package.version field"):
                relver.table_version(manifest, "package")

    def test_release_version_matches_without_tomllib(self) -> None:
        for crate in ("aw-cli", "aw-package"):
            self.manifest(f"src/aw/crates/{crate}/Cargo.toml", '[package]\nversion = "0.2.4"\n')
        for directory in relver.BUNDLED_PROVIDER_DIRS:
            self.manifest(f"{directory}/Cargo.toml", '[package]\nversion = "0.2.4"\n')
        for kind, _, directory in sdk_candidate.SDK_PACKAGES:
            if kind == "npm":
                self.manifest(f"{directory}/package.json", json.dumps({"version": "0.2.4"}))
            else:
                self.manifest(f"{directory}/pyproject.toml", '[project]\nversion = "0.2.4"\n')
        with mock.patch.object(relver, "tomllib", None):
            self.assertEqual(relver.release_version(self.root), "0.2.4")
            self.manifest(
                "src/aw/crates/aw-package/Cargo.toml", '[package]\nversion = "0.3.0"\n'
            )
            with self.assertRaisesRegex(ValueError, "inconsistent AW release versions"):
                relver.release_version(self.root)


if __name__ == "__main__":
    unittest.main()
