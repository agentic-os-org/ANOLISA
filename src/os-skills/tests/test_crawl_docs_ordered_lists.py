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
from unittest.mock import patch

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

    def test_table_lists_keep_each_step_in_the_same_cell_on_its_own_line(self) -> None:
        lines = self.convert(
            "<table><tr><th>Commands</th><th>Result</th></tr>"
            '<tr><td><ol start="4"><li>Stop</li><li value="8">Start</li></ol></td>'
            "<td>OK</td></tr>"
            "<tr><td><ul><li><code>run</code></li><li>Wait</li></ul></td>"
            "<td>Done</td></tr></table>"
        )
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[2], "| 4. Stop<br>8. Start | OK |")
        self.assertEqual(lines[3], "| - `run`<br>- Wait | Done |")

    def test_nested_cell_list_preserves_breaks_and_rows(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        lines = self.convert(
            "<table><tr><th>Steps</th><th>Result</th></tr>"
            "<tr><td><ol><li>Check<ul><li>A</li><li>B</li></ul></li>"
            "<li>Finish</li></ol></td><td>OK</td></tr></table>"
        )
        rendered = MarkdownIt().enable("table").render("\n".join(lines))
        self.assertEqual(rendered.count("<td>"), 2)
        self.assertIn("<td>1. Check<br>- A<br>- B<br>2. Finish</td>", rendered)
        self.assertIn("<td>OK</td>", rendered)

    def test_multiline_code_in_a_step_does_not_gain_literal_break_tags(self) -> None:
        lines = self.convert(
            "<table><tr><th>Commands</th></tr>"
            "<tr><td><ul><li><code>echo test\nok</code></li>"
            "<li>End</li></ul></td></tr></table>"
        )
        self.assertIn("`echo test", lines[2])
        self.assertNotIn("test<br>ok", lines[2])
        self.assertIn("ok`<br>- End", lines[2])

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

    def test_numbering_is_local_even_with_equal_items_and_an_empty_reset(self) -> None:
        self.assertEqual(
            self.convert(
                '<ol reversed><li>A</li><li value="8"></li><li>A</li>'
                '<li>A<ol start="-1"><li>A</li><li>A</li></ol></li><li>A</li></ol>'
            ),
            ["5. A", "7. A", "6. A", "   -1. A", "   0. A", "5. A"],
        )

    def test_numbering_does_not_rescan_previous_items(self) -> None:
        count = 32
        html = '<ol start="7">' + "<li>same</li>" * count + "</ol>"
        with patch.object(
            self.crawler, "_html_int_attribute", wraps=self.crawler._html_int_attribute
        ) as read_int:
            lines = self.convert(html)
        self.assertEqual(lines, [f"{i + 7}. same" for i in range(count)])
        # One start and at most one value lookup per item, independent of timing.
        self.assertLessEqual(read_int.call_count, count + 1)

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
