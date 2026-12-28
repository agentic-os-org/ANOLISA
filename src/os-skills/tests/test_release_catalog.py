"""Exercise the release-catalog CLI used by installation and adapter checks."""

import ast
import os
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


class ReleaseCatalogStageBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        (self.source / "packaging").mkdir(parents=True)
        (self.source / "packaging/released-skills.txt").write_text(
            "devops/released\nothers/second\n", encoding="utf-8"
        )
        for name, content in (
            ("devops/released/SKILL.md", "released skill\n"),
            ("others/second/SKILL.md", "second skill\n"),
        ):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def run_catalog(self, *arguments: object) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT)] + [str(argument) for argument in arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    def snapshot(self) -> dict:
        return {
            path.relative_to(self.source).as_posix(): path.read_bytes()
            for path in self.source.rglob("*")
            if path.is_file()
        }

    def assert_rejected(self, destination: Path, layout: str, conflict: Path = None) -> subprocess.CompletedProcess:
        existed = destination.exists()
        before = self.snapshot()
        result = self.run_catalog("stage", self.source, destination, "--layout", layout)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("outside released Skill directories", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if conflict is not None:
            self.assertIn(str(conflict), result.stderr)
        if not existed:
            self.assertFalse(destination.exists())
        self.assertEqual(self.snapshot(), before)
        return result

    def test_valid_sibling_layouts_copy_released_skills(self) -> None:
        for layout, destination, expected in (
            ("flat", self.source / "build" / "flat", ["released/SKILL.md", "second/SKILL.md"]),
            ("source", self.source / "build" / "source", ["devops/released/SKILL.md", "others/second/SKILL.md"]),
            ("flat", self.root / "outside-flat", ["released/SKILL.md", "second/SKILL.md"]),
        ):
            with self.subTest(layout=layout, destination=destination):
                result = self.run_catalog("stage", self.source, destination, "--layout", layout)
                self.assertEqual(result.returncode, 0, result.stderr)
                found = sorted(
                    path.relative_to(destination).as_posix()
                    for path in destination.rglob("SKILL.md")
                )
                self.assertEqual(found, expected)

    def test_destination_equal_to_or_inside_released_skill_is_rejected(self) -> None:
        for layout in ("flat", "source"):
            for destination in (
                self.source / "devops/released",
                self.source / "devops/released/build-output",
                self.source / "others/second/nested/out",
            ):
                with self.subTest(layout=layout, destination=destination):
                    self.assert_rejected(destination, layout, destination)

    def test_dotdot_and_symlink_aliases_into_released_skill_are_rejected(self) -> None:
        dotdot = self.source / "devops/released/../released/build"
        self.assert_rejected(dotdot, "source", dotdot)
        if os.name == "nt":
            return
        alias = self.root / "skill-alias"
        alias.symlink_to(self.source / "devops/released", target_is_directory=True)
        destination = alias / "build"
        before = self.snapshot()
        result = self.run_catalog("stage", self.source, destination, "--layout", "flat")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("outside released Skill directories", result.stderr)
        self.assertIn(str(destination), result.stderr)
        self.assertFalse(destination.exists())
        self.assertEqual(self.snapshot(), before)

    def test_target_collisions_report_the_conflicting_target_path(self) -> None:
        for layout, destination, target in (
            ("flat", self.source / "devops", self.source / "devops/released"),
            ("source", self.source, self.source / "devops/released"),
        ):
            with self.subTest(layout=layout):
                before = self.snapshot()
                result = self.run_catalog("stage", self.source, destination, "--layout", layout)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("staging target", result.stderr)
                self.assertIn(str(target), result.stderr)
                self.assertIn("outside released Skill directories", result.stderr)
                self.assertEqual(self.snapshot(), before)

    def test_failed_staging_leaves_no_output_and_retry_succeeds(self) -> None:
        rejected = self.source / "devops/released/retry-output"
        self.assert_rejected(rejected, "flat", rejected)
        destination = self.source / "build" / "retry"
        result = self.run_catalog("stage", self.source, destination, "--layout", "flat")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((destination / "released/SKILL.md").is_file())
        paths = self.run_catalog("paths", self.source)
        self.assertEqual(paths.returncode, 0, paths.stderr)
        self.assertEqual(
            paths.stdout.splitlines(),
            ["./devops/released/SKILL.md", "./others/second/SKILL.md"],
        )

    def test_symlink_loop_is_a_handled_error(self) -> None:
        if os.name == "nt":
            self.skipTest("symlink loop test needs POSIX links")
        loop = self.root / "loop"
        loop.symlink_to(loop)
        before = self.snapshot()
        result = self.run_catalog("stage", self.source, loop / "stage", "--layout", "flat")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Too many levels of symbolic links", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
