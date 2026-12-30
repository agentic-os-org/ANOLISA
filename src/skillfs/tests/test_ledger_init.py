"""Offline publication checks for the SkillFS seed directory."""

import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "container/ledger-init.py"
seed = runpy.run_path(str(SCRIPT))["seed"]


class SeedPublicationTest(unittest.TestCase):
    def test_failed_publish_preserves_empty_source_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            skill = root / "package/sample"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("hello", encoding="utf-8")
            source = root / "source"
            source.mkdir()
            original = source.stat()

            with (
                patch.object(Path, "rename", side_effect=OSError("publish failed")),
                self.assertRaisesRegex(OSError, "publish failed"),
            ):
                seed(skill.parent, source)

            self.assertTrue(source.is_dir())
            self.assertEqual(source.stat().st_ino, original.st_ino)
            self.assertEqual(list(source.iterdir()), [])
            self.assertEqual(seed(skill.parent, source), [source / "sample"])
            self.assertEqual((source / "sample/SKILL.md").read_bytes(), b"hello")
