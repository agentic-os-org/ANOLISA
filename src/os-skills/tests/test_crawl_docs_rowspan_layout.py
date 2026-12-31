# SPDX-License-Identifier: Apache-2.0
"""Regression tests for rowspan/colspan layout in crawl_docs.py without crawler deps."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
SCRIPT = TESTS_DIR.parent / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_crawl_docs import _SimpleTag, _build_stub_modules, _simple_soup


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _build_stub_modules()):
        spec = importlib.util.spec_from_file_location(
            "anolisa_crawl_docs_rowspan_layout", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsRowSpanLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crawl_docs = _load_crawl_docs()

    def expand(self, html: str) -> list[list[str]]:
        body = _simple_soup(html)
        self.crawl_docs._expand_row_spans(body)
        return [
            [cell.get_text() for cell in row.children if isinstance(cell, _SimpleTag)]
            for table in body.find_all("table")
            for row in table.find_all("tr")
        ]

    def test_short_row_keeps_carried_cell_in_its_column(self):
        self.assertEqual(
            self.expand(
                "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
                '<tr><td>a</td><td>b</td><td rowspan="2">C</td></tr>'
                "<tr><td>d</td></tr></table>"
            ),
            [["A", "B", "C"], ["a", "b", "C"], ["d", "", "C"]],
        )

    def test_converter_sees_one_row_group_with_a_full_width_header(self):
        html = (
            '<div class="markdown-body"><table><caption>Setup</caption>'
            '<tbody><tr><th>OS</th></tr><tr><td rowspan="0">Linux</td></tr></tbody>'
            '<tbody><tr><td colspan="2">macOS</td><td>run</td></tr></tbody>'
            '</table></div>'
        )
        with mock.patch.object(self.crawl_docs, "_convert_guide", return_value="table") as convert:
            self.crawl_docs.extract_markdown(html, "/guide")
        table = _simple_soup(convert.call_args.args[0]).find("table")
        rows = table.find_all("tr")
        self.assertEqual([row.get_text() for row in rows], ["OS", "Linux", "macOSrun"])
        self.assertEqual(len(rows[0].find_all(("th", "td"))), 3)
        self.assertIs(rows[0].parent, rows[-1].parent)

    def test_empty_row_keeps_carried_cell_in_its_column(self):
        self.assertEqual(
            self.expand(
                "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
                '<tr><td>a</td><td rowspan="2">B</td><td>c</td></tr>'
                "<tr></tr></table>"
            ),
            [["A", "B", "C"], ["a", "B", "c"], ["", "B"]],
        )

    def test_colspan_stops_before_carried_cells(self):
        self.assertEqual(
            self.expand(
                "<table><tr><th>A</th><th>B</th><th>C</th><th>D</th></tr>"
                '<tr><td>a</td><td rowspan="2">B</td><td>c</td>'
                '<td rowspan="2">D</td></tr>'
                '<tr><td colspan="4">E</td></tr></table>'
            ),
            [["A", "B", "C", "D"], ["a", "B", "c", "D"], ["E", "B", "", "D"]],
        )

    def test_span_attributes_use_html_integer_parsing(self):
        body = _simple_soup(
            "<table><tr><th>A</th><th>B</th><th>C</th><th>D</th></tr>"
            '<tr><td colspan=" 2abc ">wide</td><td>c</td><td>d</td></tr>'
            '<tr><td rowspan="+2">tall</td><td>b</td><td>c</td><td>d</td></tr>'
            "<tr><td>b2</td><td>c2</td><td>d2</td></tr></table>"
        )
        self.crawl_docs._expand_row_spans(body)
        rows = body.find_all("tr")
        self.assertEqual(rows[1].children[0].get("colspan"), "2")
        self.assertEqual(
            [cell.get_text() for cell in rows[3].children],
            ["tall", "b2", "c2", "d2"],
        )

    def test_invalid_span_attributes_default_to_one(self):
        body = _simple_soup(
            "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
            '<tr><td colspan="-2">a</td><td colspan="abc">b</td>'
            '<td colspan="0">c</td></tr></table>'
        )
        self.crawl_docs._expand_row_spans(body)
        row = body.find_all("tr")[1]
        self.assertEqual([cell.get("colspan") for cell in row.children], ["1", "1", "1"])
        self.assertEqual([cell.get_text() for cell in row.children], ["a", "b", "c"])


if __name__ == "__main__":
    unittest.main()
