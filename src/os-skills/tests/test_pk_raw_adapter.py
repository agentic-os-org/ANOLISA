"""Check framework ownership in the manifest shipped inside raw archives."""

import sys
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "packaging"), *sys.path]):
    from raw import package as packager


HEADER = """manifest_version = 2
anolisa_min_version = "0.1.15"

[component]
name = "os-skills"
version = "1.2.3"

[install]
modes = ["system"]

"""


def adapter(framework: str, *skills: str) -> str:
    parent = f"""[[adapters]] # {framework} bundle
framework = "{framework}"
name = "bundle-{framework}"
display_name = "Skills for {framework}"
adapter_type = "skill_bundle"
trust = "first-party"
dest = "{{datadir}}/skills"
detect = {{ binary = "{framework}-cli" }}

"""
    return parent + "".join(
        f"""[[adapters.{framework}.skills]]
name = "{name}"
source = "{{datadir}}/skills/{name}/"

"""
        for name in skills
    )


OPENCLAW = adapter("openclaw", "alpha", "trial", "beta")
HERMES = adapter("hermes", "beta")


class RawAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "src"
        self.output = Path(temporary.name) / "out"
        self.manifest = self.source / "component.toml"
        catalog = self.source / "packaging/released-skills.txt"
        catalog.parent.mkdir(parents=True)
        catalog.write_text("ai/alpha\nai/beta\n", encoding="utf-8")
        for name in ("alpha", "beta"):
            path = self.source / "ai" / name / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(name, encoding="utf-8")

        # Only Git's inventory is synthetic. Exercise the release filter and writer.
        inventory = patch.object(packager.subprocess, "run")
        self.git = inventory.start()
        self.addCleanup(inventory.stop)
        self.git.return_value.stdout = b"ai/alpha/SKILL.md\0ai/beta/SKILL.md\0"

    def build(self, tables: str, arch: str = "x86_64") -> dict:
        text = HEADER + tables
        self.manifest.write_text(text, encoding="utf-8")
        archive = packager.package(self.source, self.output, "1.2.3", arch, 0)
        self.assertEqual(self.manifest.read_text(encoding="utf-8"), text)
        with tarfile.open(archive) as tar:
            contract = tar.extractfile("./.anolisa/component.toml").read()
        return tomllib.loads(contract.decode("utf-8"))

    def test_both_orders_preserve_parent_fields_and_filtered_skills(self) -> None:
        for first, second in ((OPENCLAW, HERMES), (HERMES, OPENCLAW)):
            tables = first + second
            expected = tomllib.loads(tables)["adapters"]
            for entry in expected:
                framework = entry["framework"]
                entry["source"] = ".anolisa"
                entry["dest"] = f"{{datadir}}/adapters/os-skills/{framework}"
                skills = entry[framework]["skills"]
                entry[framework]["skills"] = [
                    skill for skill in skills if skill["name"] != "trial"
                ]
            for arch in ("x86_64", "aarch64"):
                with self.subTest(first=expected[0]["framework"], arch=arch):
                    self.assertEqual(self.build(tables, arch)["adapters"], expected)

    def test_parent_survives_when_all_its_skills_are_filtered(self) -> None:
        tables = adapter("hermes", "trial") + OPENCLAW
        hermes, openclaw = self.build(tables)["adapters"]
        self.assertNotIn("hermes", hermes)
        self.assertEqual(hermes["dest"], "{datadir}/adapters/os-skills/hermes")
        self.assertEqual(openclaw["dest"], "{datadir}/adapters/os-skills/openclaw")

    def assert_rejected(self, tables: str, message: str) -> None:
        self.manifest.write_text(HEADER + tables, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, message):
            packager.package(self.source, self.output, "1.2.3", "x86_64", 0)
        self.git.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_requires_one_parent_per_framework(self) -> None:
        for tables in (
            "",
            HERMES,
            OPENCLAW + adapter("openclaw"),
            HERMES + OPENCLAW + adapter("hermes"),
        ):
            with self.subTest(tables=tables):
                self.assert_rejected(tables, "raw adapter layout requires one table")

    def test_catalog_still_rejects_unknown_or_mismatched_frameworks(self) -> None:
        self.assert_rejected(
            adapter("unknown") + OPENCLAW, "unsupported OS Skills adapter framework"
        )
        self.assert_rejected(
            HERMES.replace("hermes.skills", "openclaw.skills") + OPENCLAW,
            "invalid OS Skills adapter entry",
        )

    def test_parent_must_supply_original_trust_and_destination(self) -> None:
        broken = HERMES.replace("first-party", "third-party")
        self.assert_rejected(broken + OPENCLAW, "raw contract source")


if __name__ == "__main__":
    unittest.main()
