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


    def test_release_manifest_accepts_crlf_line_endings(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("release_catalog_crlf", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        crlf_manifest = (
            '[component]\r\nname = "os-skills"\r\n'
            '[[adapters]]\r\nframework = "hermes"\r\n'
            '[[adapters.hermes.skills]]\r\nname = "released"\r\n'
            'source = "{datadir}/skills/released/"\r\n'
            '[[adapters.hermes.skills]]\r\nname = "incubating"\r\n'
            'source = "{datadir}/skills/incubating/"\r\n'
        )
        filtered = module.release_manifest(crlf_manifest, [Path("devops/released")])
        self.assertIn('name = "released"\r\n', filtered)
        self.assertNotIn("incubating", filtered)

    def test_read_catalog_and_manifest_accept_utf8_bom(self) -> None:
        (self.source / "packaging/released-skills.txt").write_bytes(
            b"\xef\xbb\xbf# default delivery\r\ndevops/released\r\n"
        )
        (self.source / "component.toml").write_bytes(
            b"\xef\xbb\xbf"
            + (self.source / "component.toml")
            .read_text(encoding="utf-8")
            .encode("utf-8")
        )
        output = self.source / "filtered-bom.toml"
        result = self.run_catalog("manifest", str(self.source), str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = output.read_text(encoding="utf-8")
        self.assertIn('name = "released"', rendered)
        self.assertNotIn("incubating", rendered)
        self.assertFalse(rendered.startswith("\ufeff"))

if __name__ == "__main__":
    unittest.main()
