"""Exercise the release-catalog CLI used by installation and adapter checks."""

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging/release_catalog.py"


class ReleaseCatalogCliTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        (self.source / "packaging").mkdir()
        (self.source / "packaging/released-skills.txt").write_text(
            "# default delivery\ndevops/released\n", encoding="utf-8"
        )
        for name in ("released", "incubating"):
            skill = self.source / "devops" / name
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(name + "\n", encoding="utf-8")
        (self.source / "component.toml").write_text(
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "hermes"\n'
            '[[adapters.hermes.skills]]\nname = "released"\n'
            'source = "{datadir}/skills/released/"\n'
            '[[adapters.hermes.skills]]\nname = "incubating"\n'
            'source = "{datadir}/skills/incubating/"\n',
            encoding="utf-8",
        )

    def run_catalog(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    def test_paths_output_is_relative_skill_manifests_in_catalog_order(self) -> None:
        result = self.run_catalog("paths", str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "./devops/released/SKILL.md\n")

    def test_manifest_and_staging_exclude_incubating_skill(self) -> None:
        output = self.source / "filtered.toml"
        result = self.run_catalog("manifest", str(self.source), str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('name = "released"', output.read_text(encoding="utf-8"))
        self.assertNotIn("incubating", output.read_text(encoding="utf-8"))
        for layout, manifest in (
            ("source", "devops/released/SKILL.md"),
            ("flat", "released/SKILL.md"),
        ):
            destination = self.source / layout
            result = self.run_catalog(
                "stage", str(self.source), str(destination), "--layout", layout
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                list(destination.rglob("SKILL.md")), [destination / manifest]
            )

    def test_stage_checks_all_skills_before_creating_the_destination(self) -> None:
        catalog = self.source / "packaging/released-skills.txt"
        catalog.write_text("devops/released\ndevops/incubating\n", encoding="utf-8")
        skill = self.source / "devops/incubating"
        output = skill / "build" / "output"
        result = self.run_catalog(
            "stage", str(self.source), str(output), "--layout", "flat"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("overlaps a released Skill", result.stderr)
        self.assertFalse(output.parent.exists())

    def test_stage_resolves_symlinked_output_parents(self) -> None:
        alias = self.source / "alias"
        skill = self.source / "devops/released"
        try:
            alias.symlink_to(skill, target_is_directory=True)
        except (NotImplementedError, OSError) as error:
            self.skipTest(str(error))
        result = self.run_catalog(
            "stage", str(self.source), str(alias / "build-output"), "--layout", "source"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("overlaps a released Skill", result.stderr)
        self.assertFalse((skill / "build-output").exists())

    def test_stage_rejects_targets_that_map_back_to_a_released_skill(self) -> None:
        for layout, destination in (
            ("flat", self.source / "devops"),
            ("source", self.source),
        ):
            with self.subTest(layout=layout):
                result = self.run_catalog(
                    "stage", str(self.source), str(destination), "--layout", layout
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("overlaps a released Skill", result.stderr)

    def test_missing_action_reports_usage(self) -> None:
        result = self.run_catalog()
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    @unittest.skipIf(
        sys.version_info < (3, 8),
        "Older interpreters parse these tools when running them",
    )
    def test_catalog_tools_keep_python36_syntax(self) -> None:
        for name in ("release_catalog.py", "cosh_manifests.py"):
            source = (ROOT / "packaging" / name).read_text(encoding="utf-8")
            ast.parse(source, filename=name, feature_version=(3, 6))


if __name__ == "__main__":
    unittest.main()
