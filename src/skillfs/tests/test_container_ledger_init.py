#!/usr/bin/env python3
"""Regression tests for skillfs/container/ledger-init.py seed validation."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "container" / "ledger-init.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ledger_init", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestLedgerInitSeed(unittest.TestCase):
    def _make_package(self, root: Path) -> Path:
        pkg = root / "package"
        skill = pkg / "demo-skill"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo-skill\n---\nBody.\n", encoding="utf-8")
        return pkg

    def test_non_directory_source_raises_value_error(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pkg = self._make_package(root)
            source_file = root / "not-a-dir"
            source_file.write_text("oops\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                mod.seed(pkg, source_file)

    def test_symlinked_seed_marker_is_rejected(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pkg = self._make_package(root)
            source = root / "source"
            mod.seed(pkg, source)

            marker = source / ".skillfs-seed.json"
            external = root / "external-seed.json"
            external.write_text(marker.read_text(encoding="utf-8"), encoding="utf-8")
            marker.unlink()
            marker.symlink_to(external)

            with self.assertRaises(ValueError):
                mod.seed(pkg, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
