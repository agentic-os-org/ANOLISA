"""Regression tests for duplicate [[adapters]] frameworks in release_catalog."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
SCRIPT = PACKAGING / "release_catalog.py"
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))

from release_catalog import release_manifest  # noqa: E402


class DuplicateAdapterFrameworkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.released = [Path("system-admin/released")]

    def test_rejects_consecutive_duplicate_adapter_framework(self) -> None:
        manifest = (
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "openclaw"\n'
            '[[adapters.openclaw.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
            '[[adapters]]\nframework = "openclaw"\n'
        )
        with self.assertRaisesRegex(
            ValueError, "duplicate OS Skills adapter framework: openclaw"
        ):
            release_manifest(manifest, self.released)

    def test_rejects_interleaved_duplicate_adapter_framework(self) -> None:
        manifest = (
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "openclaw"\n'
            '[[adapters.openclaw.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
            '[[adapters]]\nframework = "hermes"\n'
            '[[adapters.hermes.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
            '[[adapters]]\nframework = "openclaw"\n'
        )
        with self.assertRaisesRegex(
            ValueError, "duplicate OS Skills adapter framework: openclaw"
        ):
            release_manifest(manifest, self.released)

    def test_cli_manifest_fails_without_writing_output_on_duplicate_framework(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / "packaging").mkdir()
            (source / "packaging/released-skills.txt").write_text(
                "system-admin/released\n", encoding="utf-8"
            )
            skill = source / "system-admin/released"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("released\n", encoding="utf-8")
            (source / "component.toml").write_text(
                '[component]\nname = "os-skills"\n'
                '[[adapters]]\nframework = "hermes"\n'
                '[[adapters.hermes.skills]]\nname = "released"\n'
                'source = "{datadir}/skills/released/"\n'
                '[[adapters]]\nframework = "hermes"\n',
                encoding="utf-8",
            )
            output = source / "filtered.toml"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "manifest", str(source), str(output)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn(
                "duplicate OS Skills adapter framework: hermes", result.stderr
            )
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

    def test_allows_distinct_openclaw_and_hermes_adapters(self) -> None:
        manifest = (
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "openclaw"\n'
            '[[adapters.openclaw.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
            '[[adapters.openclaw.skills]]\nname = "incubating"\n'
            'source = "{datadir}/skills/incubating/"\n'
            '[[adapters]]\nframework = "hermes"\n'
            '[[adapters.hermes.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
        )
        filtered = release_manifest(manifest, self.released)
        self.assertIn('framework = "openclaw"', filtered)
        self.assertIn('framework = "hermes"', filtered)
        self.assertNotIn("incubating", filtered)


if __name__ == "__main__":
    unittest.main()
