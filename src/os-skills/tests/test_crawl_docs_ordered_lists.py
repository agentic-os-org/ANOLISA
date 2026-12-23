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
"""Regression tests for ordered-list numbering in the ANOLISA guide crawler."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
)


class CrawlDocsOrderedListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            for package in ("markdownify", "requests", "bs4"):
                __import__(package)
        except ImportError:
            raise unittest.SkipTest("requires the crawler dependencies")
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_lists", SCRIPT)
        cls.crawler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.crawler)

    def convert(self, html: str) -> list[str]:
        page = f'<div class="markdown-body">{html}</div>'
        content = self.crawler.extract_markdown(page, "/zh/alinux/agentic-os")["content"]
        return [line for line in content.splitlines() if line.strip()]

    def test_explicit_li_value_resets_following_numbers(self) -> None:
        self.assertEqual(
            self.convert(
                '<ol start="4"><li>four</li><li value="9">nine</li><li>ten</li></ol>'
            ),
            ["4. four", "9. nine", "10. ten"],
        )

    def test_reversed_list_decrements_from_item_count(self) -> None:
        self.assertEqual(
            self.convert("<ol reversed><li>two</li><li>one</li></ol>"),
            ["2. two", "1. one"],
        )

    def test_reversed_list_uses_start_and_explicit_values(self) -> None:
        self.assertEqual(
            self.convert(
                '<ol reversed start="5"><li value="8">eight</li>'
                "<li>seven</li><li>six</li></ol>"
            ),
            ["8. eight", "7. seven", "6. six"],
        )

    def test_invalid_list_attributes_fall_back_to_sequence(self) -> None:
        huge = "9" * 5000
        self.assertEqual(
            self.convert(
                '<ol start="bad"><li>one</li><li value="also-bad">two</li>'
                f'<li value="{huge}">three</li></ol>'
            ),
            ["1. one", "2. two", "3. three"],
        )


if __name__ == "__main__":
    unittest.main()
