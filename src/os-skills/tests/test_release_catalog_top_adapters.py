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
"""Regression tests for top-level adapters declarations in release_catalog.py."""

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "release_catalog.py"


def _load_release_catalog():
    spec = importlib.util.spec_from_file_location("release_catalog_top_adapters_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseCatalogTopLevelAdaptersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = _load_release_catalog()
        self.released = [Path("devops/released")]

    def test_rejects_top_level_inline_and_dotted_adapters_declarations(self) -> None:
        cases = (
            (
                "inline-array",
                'adapters = [{ framework = "hermes", hermes = { skills = [{ name = "incubating", source = "{datadir}/skills/incubating/" }] } }]\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "dotted-key",
                'adapters.hermes = { skills = [{ name = "incubating", source = "{datadir}/skills/incubating/" }] }\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "quoted-key",
                '"adapters" = [{ framework = "hermes" }]\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "single-quoted-dotted-key",
                "'adapters'.hermes = { skills = [] }\n"
                '[component]\nname = "os-skills"\n',
            ),
            (
                "dotted-prefix-bare",
                'x.adapters = [{ framework = "hermes" }]\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "dotted-prefix-quoted-first",
                '"x".adapters = [{ framework = "hermes" }]\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "dotted-prefix-quoted-adapters",
                'x."adapters" = [{ framework = "hermes" }]\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "dotted-prefix-spaced",
                'x . adapters = [{ framework = "hermes" }]\n'
                '[component]\nname = "os-skills"\n',
            ),
            (
                "dotted-prefix-hyphenated",
                'x-y.adapters = [{ framework = "hermes" }]\n'
                '[component]\nname = "os-skills"\n',
            ),
        )
        for label, manifest in cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    self.catalog.release_manifest(manifest, self.released)

    def test_allows_unrelated_top_level_keys_with_adapters_prefix(self) -> None:
        manifest = (
            '# adapters = []\n'
            'adapters_note = "ok"\n'
            'adapters-x = "ok"\n'
            '[component]\nname = "os-skills"\n'
            '[[adapters]]\nframework = "hermes"\n'
            '[[adapters.hermes.skills]]\n'
            'name = "released"\n'
            'source = "{datadir}/skills/released/"\n'
        )
        filtered = self.catalog.release_manifest(manifest, self.released)
        self.assertIn('adapters_note = "ok"', filtered)
        self.assertIn('adapters-x = "ok"', filtered)
        self.assertIn('name = "released"', filtered)


if __name__ == "__main__":
    unittest.main()
