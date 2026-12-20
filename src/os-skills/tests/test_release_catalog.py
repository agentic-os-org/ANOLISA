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

    def _assert_rejected_symlink(self, result: subprocess.CompletedProcess, expected_link: Path) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        prefix = "os-skills release catalog: OS Skills staging destination must not be or traverse a symlink: "
        self.assertTrue(result.stderr.startswith(prefix), result.stderr)
        reported = Path(result.stderr[len(prefix) :].strip())
        self.assertEqual(reported.name, expected_link.name, result.stderr)
        self.assertEqual(reported.parent.resolve(), expected_link.parent.resolve(), result.stderr)

    def test_stage_rejects_symlink_destination_and_ancestor(self) -> None:
        outside = self.source / "outside"
        outside.mkdir()
        link = self.source / "link"
        link.symlink_to(outside)
        for destination in (link, link / "nested" / "stage"):
            with self.subTest(destination=destination):
                result = self.run_catalog(
                    "stage", str(self.source), str(destination), "--layout", "flat"
                )
                self._assert_rejected_symlink(result, link)
                self.assertEqual(list(outside.iterdir()), [])

    def test_stage_rejects_symlink_loop_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as other_tmp:
            other_root = Path(other_tmp)
            loop_a = other_root / "loop_a"
            loop_b = other_root / "loop_b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
            # Run with source != other_root so _match_base_prefix() exercises resolve() on the loop.
            result = self.run_catalog(
                "stage", str(self.source), str(loop_a / "stage"), "--layout", "flat"
            )
            self._assert_rejected_symlink(result, loop_a)

    def test_stage_rejects_escape_link_outside_source_and_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as other_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            escape_link = Path(other_tmp) / "escape-link"
            outside = Path(outside_tmp)
            escape_link.symlink_to(outside)
            result = self.run_catalog(
                "stage", str(self.source), str(escape_link / "nested" / "stage"), "--layout", "flat"
            )
            self._assert_rejected_symlink(result, escape_link)
            self.assertEqual(list(outside.iterdir()), [])

    def test_stage_allows_symlinked_prefix_and_matches_relative_paths(self) -> None:
        alias = self.source.parent / f"{self.source.name}-alias"
        alias.symlink_to(self.source)
        self.addCleanup(alias.unlink)

        # Positive case: staging beneath a legitimate symlinked base prefix succeeds.
        for destination in (alias / "flat-abs", Path("flat-rel")):
            with self.subTest(positive=destination):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "stage", str(alias), str(destination), "--layout", "flat"],
                    cwd=str(alias),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue((self.source / destination.name / "released" / "SKILL.md").is_file())

        # Negative case: symlinked descendants below the trusted prefix fail identically
        # for both absolute and relative destination paths.
        outside = self.source / "outside-prefix"
        outside.mkdir()
        link = self.source / "bad-link"
        link.symlink_to(outside)
        for destination, expected_link in (
            (alias / "bad-link" / "nested" / "stage", alias / "bad-link"),
            (Path("bad-link/nested/stage"), link),
        ):
            with self.subTest(negative=destination):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "stage", str(alias), str(destination), "--layout", "flat"],
                    cwd=str(alias),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                )
                self._assert_rejected_symlink(result, expected_link)
                self.assertEqual(list(outside.iterdir()), [])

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
