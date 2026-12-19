# SPDX-License-Identifier: Apache-2.0
"""Regression tests for symlinked MANIFEST and unterminated final receipt lines in os-skills Makefile."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

OS_SKILLS_DIR = Path(__file__).resolve().parents[1]


class MakefileManifestEdgeTests(unittest.TestCase):
    def _make(self, target: str, skills_dir: Path, component_dir: Path, manifest: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "make",
                "-C",
                str(OS_SKILLS_DIR),
                target,
                "INSTALL_PROFILE=system",
                f"SKILLS_DIR={skills_dir}",
                f"COMPONENT_DIR={component_dir}",
                f"MANIFEST={manifest}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_uninstall_processes_unterminated_final_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_dir = root / "skills"
            comp_dir = root / "comp"
            manifest = comp_dir / "install-manifest"
            (skills_dir / "alpha-skill").mkdir(parents=True)
            (skills_dir / "alpha-skill/SKILL.md").write_text("# Alpha\n", encoding="utf-8")
            comp_dir.mkdir(parents=True)
            manifest.write_text(f"# skills_dir={skills_dir}\nalpha-skill", encoding="utf-8")

            res = self._make("uninstall", skills_dir, comp_dir, manifest)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse((skills_dir / "alpha-skill").exists())
            self.assertFalse(manifest.exists())

    def test_uninstall_rejects_unterminated_invalid_final_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_dir = root / "skills"
            comp_dir = root / "comp"
            manifest = comp_dir / "install-manifest"
            (skills_dir / "alpha-skill").mkdir(parents=True)
            comp_dir.mkdir(parents=True)
            manifest.write_text(f"# skills_dir={skills_dir}\nalpha-skill\n../escape", encoding="utf-8")

            res = self._make("uninstall", skills_dir, comp_dir, manifest)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("unreadable receipt entry", res.stderr)
            self.assertTrue((skills_dir / "alpha-skill").exists())

    def test_install_and_uninstall_reject_symlinked_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_dir = root / "skills"
            comp_dir = root / "comp"
            skills_dir.mkdir(parents=True)
            comp_dir.mkdir(parents=True)
            victim = root / "victim.txt"
            victim.write_text(f"# skills_dir={skills_dir}\n", encoding="utf-8")
            manifest = comp_dir / "install-manifest"
            manifest.symlink_to(victim)

            res_inst = self._make("install", skills_dir, comp_dir, manifest)
            self.assertNotEqual(res_inst.returncode, 0, res_inst.stdout + res_inst.stderr)
            self.assertTrue(manifest.is_symlink())
            self.assertEqual(victim.read_text(encoding="utf-8"), f"# skills_dir={skills_dir}\n")

            res_uninst = self._make("uninstall", skills_dir, comp_dir, manifest)
            self.assertNotEqual(res_uninst.returncode, 0, res_uninst.stdout + res_uninst.stderr)
            self.assertTrue(manifest.is_symlink())
            self.assertTrue(victim.exists())


if __name__ == "__main__":
    unittest.main()
