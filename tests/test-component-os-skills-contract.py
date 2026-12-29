#!/usr/bin/env python3
"""Check the os-skills registry contract against the payload the package ships."""

import unittest
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "distribution/anolisa/manifests/components/os-skills/component.toml"
SOURCE = ROOT / "src/os-skills/component.toml"
RAW_LAYOUT = ROOT / "src/os-skills/packaging/raw/layout.toml"
ADAPTER_KEYS = {"framework", "name", "display_name", "adapter_type", "trust", "dest", "detect"}


def load(path):
    return tomllib.loads(path.read_text(encoding="utf-8"))


class OsSkillsRegistryContract(unittest.TestCase):
    def setUp(self):
        self.registry = load(REGISTRY)
        self.source = load(SOURCE)
        self.raw_layout = load(RAW_LAYOUT)

    def test_registry_adapters_match_the_shipped_skill_bundle(self):
        registry = self.registry["adapters"]
        source = self.source["adapters"]
        self.assertEqual(
            [adapter["framework"] for adapter in registry],
            [adapter["framework"] for adapter in source],
        )
        for entry, expected in zip(registry, source):
            framework = entry["framework"]
            with self.subTest(framework=framework):
                # The package ships skills only. An adapter `source` names a
                # resource root that is not in the payload, and anolisa fails
                # closed when a contract declares one that does not exist.
                self.assertEqual(set(entry), ADAPTER_KEYS | {framework})
                self.assertEqual(
                    set(entry.get(framework, {})), set(expected.get(framework, {}))
                )
                for key in ("name", "display_name", "adapter_type", "trust", "dest", "detect"):
                    self.assertEqual(entry.get(key), expected.get(key), key)
                self.assertEqual(
                    {
                        (skill["name"], skill["source"])
                        for skill in entry.get(framework, {}).get("skills", [])
                    },
                    {
                        (skill["name"], skill["source"])
                        for skill in expected.get(framework, {}).get("skills", [])
                    },
                )

    def test_registry_layout_only_references_shipped_paths(self):
        self.assertEqual(
            self.registry["component"]["layout"], self.raw_layout["component"]["layout"]
        )
        self.assertEqual(
            self.registry["component"]["contract"], self.raw_layout["component"]["contract"]
        )

    def test_registry_version_matches_the_source_manifest(self):
        self.assertEqual(
            self.registry["component"]["version"], self.source["component"]["version"]
        )


if __name__ == "__main__":
    unittest.main()
