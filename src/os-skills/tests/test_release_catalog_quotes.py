# Copyright 2026 Alibaba Cloud Linux Team
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Regression tests for quote delimiter matching in release_catalog.py."""

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "release_catalog.py"


def _load_release_catalog():
    spec = importlib.util.spec_from_file_location("release_catalog_quotes_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseCatalogQuoteMatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = _load_release_catalog()
        self.released = [Path("devops/released")]

    def test_rejects_mismatched_quotes_in_adapter_skill_entries(self) -> None:
        cases = (
            (
                "mismatched-name",
                '[component]\nname = "os-skills"\n'
                '[[adapters]]\nframework = "hermes"\n'
                '[[adapters.hermes.skills]]\n'
                "name = \"released'\n"
                'source = "{datadir}/skills/released/"\n',
            ),
            (
                "mismatched-source",
                '[component]\nname = "os-skills"\n'
                '[[adapters]]\nframework = "hermes"\n'
                '[[adapters.hermes.skills]]\n'
                'name = "released"\n'
                "source = '{datadir}/skills/released/\"\n",
            ),
            (
                "both-mismatched",
                '[component]\nname = "os-skills"\n'
                '[[adapters]]\nframework = "hermes"\n'
                '[[adapters.hermes.skills]]\n'
                "name = 'released\"\n"
                "source = \"{datadir}/skills/released/'\n",
            ),
        )
        for label, manifest in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(ValueError, "invalid OS Skills adapter entry"):
                    self.catalog.release_manifest(manifest, self.released)

    def test_name_and_source_findall_preserve_string_return_contract(self) -> None:
        snippet = 'name = "qwenpaw-usage"\nsource = "{datadir}/skills/qwenpaw-usage/"\n'
        self.assertEqual(self.catalog.NAME.findall(snippet), ["qwenpaw-usage"])
        self.assertEqual(self.catalog.SOURCE.findall(snippet), ["qwenpaw-usage"])

    def test_accepts_distinct_balanced_quote_styles_per_field(self) -> None:
        manifest = (
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "hermes"\n'
            '[[adapters.hermes.skills]]\n'
            "name = 'released'\n"
            'source = "{datadir}/skills/released/"\n'
            '[[adapters.hermes.skills]]\n'
            'name = "incubating"\n'
            "source = '{datadir}/skills/incubating/'\n"
        )
        filtered = self.catalog.release_manifest(manifest, self.released)
        self.assertIn("name = 'released'", filtered)
        self.assertNotIn("incubating", filtered)


if __name__ == "__main__":
    unittest.main()
