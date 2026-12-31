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
"""Regression tests for table cells that span rows in crawl_docs.py."""

from __future__ import annotations

import importlib.util
import re
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
)


def _rows(content: str) -> list[list[str]]:
    """Return the cells of each Markdown table row, without the separator."""
    rows = []
    for line in content.splitlines():
        if line.startswith("| ") and not line.startswith("| ---"):
            # colspan renders as "||", which leaves an empty cell here.
            rows.append(re.split(r"\s*\|\s*", line.strip()[1:-1].strip()))
    return rows


class CrawlDocsRowSpanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            for package in ("markdownify", "requests", "bs4"):
                __import__(package)
        except ImportError:
            raise unittest.SkipTest("requires the crawler dependencies")
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_spans", SCRIPT)
        cls.crawler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.crawler)

    def convert(self, html: str) -> str:
        page = f'<div class="markdown-body">{html}</div>'
        return self.crawler.extract_markdown(page, "/zh/alinux/agentic-os")["content"]

    def test_consecutive_spans_in_first_column_keep_the_layer(self) -> None:
        # The architecture table on the agentic-os page has this shape.
        content = self.convert(
            "<table><tr><td><strong>层级</strong></td><td><strong>组件</strong></td>"
            "<td><strong>说明</strong></td></tr>"
            '<tr><td rowspan="2">封装交互层</td><td>cosh</td><td>Shell</td></tr>'
            "<tr><td>OS Skills</td><td>Skills</td></tr>"
            '<tr><td rowspan="3"><p>运行时层</p></td><td>AgentSecCore</td><td>Security</td></tr>'
            "<tr><td>AgentSight</td><td>Observe</td></tr>"
            "<tr><td>Tokenless</td><td>Tokens</td></tr>"
            "<tr><td>基础系统层</td><td>Alinux4</td><td>Base</td></tr></table>"
        )
        self.assertEqual(
            _rows(content),
            [
                ["**层级**", "**组件**", "**说明**"],
                ["封装交互层", "cosh", "Shell"],
                ["封装交互层", "OS Skills", "Skills"],
                ["运行时层", "AgentSecCore", "Security"],
                ["运行时层", "AgentSight", "Observe"],
                ["运行时层", "Tokenless", "Tokens"],
                ["基础系统层", "Alinux4", "Base"],
            ],
        )

    def test_spans_in_middle_and_last_columns_and_with_colspan(self) -> None:
        content = self.convert(
            "<table><tr><th>A</th><th>B</th><th>C</th><th>D</th></tr>"
            '<tr><td>a1</td><td rowspan="2">shared B</td><td>c1</td><td rowspan="3">shared D</td></tr>'
            "<tr><td>a2</td><td>c2</td></tr>"
            '<tr><td colspan="2" rowspan="2">wide</td><td>c3</td></tr>'
            "<tr><td>c4</td><td>d4</td></tr></table>"
        )
        self.assertEqual(
            _rows(content),
            [
                ["A", "B", "C", "D"],
                ["a1", "shared B", "c1", "shared D"],
                ["a2", "shared B", "c2", "shared D"],
                ["wide", "", "c3", "shared D"],
                ["wide", "", "c4", "d4"],
            ],
        )

    def test_spanning_cell_keeps_links_and_images_in_each_row(self) -> None:
        content = self.convert(
            "<table><tr><th>Layer</th><th>Tool</th></tr>"
            '<tr><td rowspan="2"><a href="/zh/layer">Runtime</a> '
            '<img src="/icon.png" alt="icon"></td><td>X</td></tr>'
            "<tr><td>Y</td></tr></table>"
        )
        cell = "[Runtime](https://help.aliyun.com/zh/layer) ![icon](https://help.aliyun.com/icon.png)"
        self.assertEqual(_rows(content), [["Layer", "Tool"], [cell, "X"], [cell, "Y"]])

    def test_spans_stop_at_row_group_and_table_end(self) -> None:
        content = self.convert(
            '<table><thead><tr><th rowspan="5">Name</th><th>Value</th></tr></thead>'
            '<tbody><tr><td rowspan="0">all</td><td>1</td></tr><tr><td>2</td></tr>'
            '<tr><td rowspan="abc">bad</td><td>3</td></tr></tbody>'
            f'<tbody><tr><td rowspan="{"9" * 5000}">last</td><td>4</td></tr></tbody></table>'
        )
        self.assertEqual(
            _rows(content),
            [["Name", "Value", ""], ["all", "1"], ["all", "2"], ["all", "bad", "3"], ["last", "4"]],
        )
        self.assertEqual(content.splitlines()[1], "| --- | --- | --- |")

    def test_header_covers_commands_in_wider_rows(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        content = self.convert(
            "<table><tr><td>Platform</td></tr>"
            '<tr><td colspan="2">Linux</td><td><code>./run</code></td></tr></table>'
        )
        html = MarkdownIt("commonmark").enable("table").render(content)
        table = self.crawler.BeautifulSoup(html, "html.parser")
        self.assertEqual(
            [[cell.get_text() for cell in row.find_all(["th", "td"])] for row in table.find_all("tr")],
            [["Platform", "", ""], ["Linux", "", "./run"]],
        )

    def test_table_metadata_does_not_hide_header(self) -> None:
        for metadata in ("<caption>Setup</caption>", "<colgroup><col><col></colgroup>"):
            with self.subTest(metadata=metadata):
                content = self.convert(
                    f"<table>{metadata}<tr><th>OS</th><th>Command</th></tr>"
                    "<tr><td>Linux</td><td>run</td></tr></table>"
                )
                self.assertEqual(
                    content.splitlines()[-3:],
                    ["| OS | Command |", "| --- | --- |", "| Linux | run |"],
                )
                if "caption" in metadata:
                    self.assertTrue(content.startswith("Setup\n\n"))

    def test_header_separator_is_emitted_once_across_groups(self) -> None:
        for group in ("thead", "tbody"):
            with self.subTest(group=group):
                content = self.convert(
                    f"<table><{group}><tr><th>OS</th><th>Command</th></tr></{group}>"
                    "<tbody><tr><th>Linux</th><td>run</td></tr></tbody>"
                    "<tbody><tr><th>macOS</th><td>start</td></tr></tbody>"
                    '<tfoot><tr><td colspan="2">Done</td></tr></tfoot></table>'
                )
                self.assertEqual(
                    content.splitlines(),
                    [
                        "| OS | Command |",
                        "| --- | --- |",
                        "| Linux | run |",
                        "| macOS | start |",
                        "| Done | |",
                    ],
                )

    def test_nested_table_spans_are_expanded_once(self) -> None:
        markup = (
            "<table><tr><th>Outer</th><th>Detail</th></tr>"
            '<tr><td rowspan="2">group</td><td><table>'
            '<tr><td rowspan="2">in</td><td>p</td></tr><tr><td>q</td></tr>'
            "</table></td></tr><tr><td>after</td></tr></table>"
        )
        soup = self.crawler.BeautifulSoup(markup, "html.parser")
        self.crawler._expand_row_spans(soup)
        outer = soup.find("table")
        rows = outer.find_all("tr", recursive=False)
        self.assertEqual(
            [[cell.get_text("/") for cell in row.find_all(["td", "th"], recursive=False)] for row in rows],
            [["Outer", "Detail"], ["group", "in/p/in/q"], ["group", "after"]],
        )
        self.assertNotIn("rowspan", str(rows[2]))

    def test_tables_without_spans_are_left_alone(self) -> None:
        markup = (
            "<p>Intro</p><table><tr><th>Key</th><th>Value</th></tr>"
            '<tr><td><a href="/doc">doc</a></td><td rowspan="1">one</td></tr>'
            '<tr><td colspan="2">both</td></tr></table>'
        )
        soup = self.crawler.BeautifulSoup(markup, "html.parser")
        before = str(soup)
        self.crawler._expand_row_spans(soup)
        self.assertEqual(str(soup), before)

    def test_nested_table_keeps_its_rows_inside_the_parent_cell(self) -> None:
        content = self.convert(
            "<table><tr><th>OS</th><th>Settings</th></tr><tr><td>Linux</td><td>"
            "<table><caption>Options</caption><tr><th>Key</th><th>Value</th></tr>"
            '<tr><td rowspan="2"><a href="/engine">engine</a></td><td><code>native|auto</code></td></tr>'
            "<tr><td>batch</td></tr></table></td></tr>"
            "<tr><td>Windows</td><td>desktop</td></tr></table>"
        )
        lines = content.splitlines()
        self.assertEqual(len(lines), 4, content)
        for line in lines:
            self.assertEqual(len(re.split(r"(?<!\\)\|", line.strip())[1:-1]), 2, line)
        self.assertEqual(
            lines[2],
            r"| Linux | Options<br>Key \| Value<br>[engine](https://help.aliyun.com/engine) \| "
            r"`native\|auto`<br>[engine](https://help.aliyun.com/engine) \| batch |",
        )
        self.assertEqual(lines[3], "| Windows | desktop |")

    def test_plain_nested_tables_do_not_create_extra_parent_columns(self) -> None:
        content = self.convert(
            "<table><tr><th>OS</th><th>Settings</th></tr><tr><td>Linux</td><td>"
            "<table><tr><th>Key</th><th>Value</th></tr>"
            "<tr><td>mode</td><td>batch</td></tr></table></td></tr></table>"
        )
        self.assertEqual(
            content.splitlines(),
            [
                "| OS | Settings |",
                "| --- | --- |",
                r"| Linux | Key \| Value<br>mode \| batch |",
            ],
        )

    def test_nested_cell_paragraphs_stay_distinct(self) -> None:
        content = self.convert(
            "<table><tr><th>OS</th><th>Settings</th></tr><tr><td>Linux</td><td>"
            "<table><tr><td><p>Build the module.</p><p>Load the module.</p></td>"
            "<td>Ready</td></tr></table></td></tr></table>"
        )
        self.assertEqual(
            re.sub(r" *<br> *", "<br>", content.splitlines()[-1]),
            r"| Linux | Build the module.<br>Load the module. \| Ready |",
        )

    def test_nested_table_is_separated_from_surrounding_inline_content(self) -> None:
        for before, after in (
            ("Before", "<strong>After</strong>"),
            ("Before<br>", "<br><strong>After</strong>"),
        ):
            with self.subTest(before=before):
                content = self.convert(
                    "<table><tr><th>OS</th><th>Settings</th></tr><tr><td>Linux</td><td>"
                    f"{before}\n<table><tr><td>Inner</td></tr></table>\n{after}"
                    "</td></tr></table>"
                )
                self.assertEqual(
                    re.sub(r" *<br> *", "<br>", content.splitlines()[-1]),
                    "| Linux | Before<br>Inner<br>**After** |",
                )

    def test_cell_pipes_stay_inside_their_cell(self) -> None:
        # The Cosh usage page carries "/mode approval [recommend|auto|trust]".
        # _rows() splits on every pipe, so count unescaped separators here.
        content = self.convert(
            "<table><tr><th>Cmd</th><th>Use</th></tr>"
            "<tr><td><code>/mode</code></td>"
            "<td><code>/mode approval [recommend|auto|trust]</code>、"
            "<code>/mode analysis [smart|auto|manual]</code></td></tr>"
            "</table>"
        )
        counts = [
            len(re.split(r"(?<!\\)\|", line.strip())[1:-1])
            for line in content.splitlines()
            if line.startswith("| ")
        ]
        self.assertTrue(counts, content)
        self.assertEqual(set(counts), {2}, content)
        self.assertIn("recommend\\|auto\\|trust", content)
        self.assertIn("smart\\|auto\\|manual", content)

    def test_span_limits_apply_to_the_renderer_too(self) -> None:
        for width in ("1001", "9" * 5000):
            with self.subTest(length=len(width)):
                text = self.convert(f'<table><tr><td colspan="{width}">value</td></tr></table>')
                self.assertEqual(text.splitlines()[0].count("|"), 1001)

    def test_whitespace_in_colspan_keeps_values_in_their_columns(self) -> None:
        text = self.convert(
            '<table><tr><th>A</th><th>B</th><th>C</th></tr>'
            '<tr><td colspan=" 2 ">both</td><td>c</td></tr></table>'
        )
        self.assertEqual(_rows(text)[-1], ["both", "", "c"])

    def test_tables_without_spans_convert_as_before(self) -> None:
        markup = (
            "<p>Intro</p><table><tr><th>Key</th><th>Value</th></tr>"
            '<tr><td><a href="/doc">doc</a></td><td rowspan="1">one</td></tr>'
            '<tr><td colspan="2">both</td></tr></table>'
        )
        self.assertEqual(
            _rows(self.convert(markup)),
            [["Key", "Value"], ["[doc](https://help.aliyun.com/doc)", "one"], ["both", ""]],
        )

    def test_rendered_table_keeps_carried_cells_in_their_columns(self) -> None:
        content = self.convert(
            "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
            '<tr><td>a</td><td rowspan="2">B</td><td>c</td></tr>'
            '<tr><td colspan="2">D</td></tr></table>'
        )
        self.assertEqual(
            _rows(content),
            [["A", "B", "C"], ["a", "B", "c"], ["D", "B"]],
        )


if __name__ == "__main__":
    unittest.main()
