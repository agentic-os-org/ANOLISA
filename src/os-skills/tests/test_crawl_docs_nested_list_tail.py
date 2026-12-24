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
"""Inline content after a nested list must stay in its parent list item."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True

import test_crawl_docs as support


def _page(body: str) -> str:
    return f'<div class="markdown-body">{body}</div>'


def _direct_paragraphs(tag):
    return [child for child in tag.children if getattr(child, "name", None) == "p"]


class CrawlDocsNestedListTailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()
        if not hasattr(cls.crawl_docs.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("requires markdownify and beautifulsoup4")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            raise unittest.SkipTest("requires markdown-it-py")
        cls.markdown = MarkdownIt("commonmark").enable("table")

    def _markdown(self, body: str) -> str:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            data = self.crawl_docs.extract_markdown(_page(body), "/guide")
        self.assertIsNotNone(data, output.getvalue())
        return data["content"]

    def _rendered(self, body: str):
        return support._simple_soup(self.markdown.render(self._markdown(body)))

    def _assert_tail_paragraph(self, body: str, tail: str = "tail") -> None:
        outer = self._rendered(body).find("li")
        self.assertIsNotNone(outer)
        nested = outer.find("ul") or outer.find("ol")
        self.assertIsNotNone(nested)
        nested_item = nested.find("li")
        self.assertEqual(nested_item.get_text(strip=True), "b")
        paragraphs = _direct_paragraphs(outer)
        self.assertEqual(paragraphs[-1].get_text(strip=True), tail)

    def test_plain_text_after_nested_list_stays_in_parent_item(self) -> None:
        for body in (
            "<ul><li>a<ul><li>b</li></ul>tail</li></ul>",
            "<ul><li>a<ul><li>b</li></ul> tail</li></ul>",
            "<ul><li>a<ul><li>b</li></ul>\n  tail</li></ul>",
            "<ol><li>a<ol><li>b</li></ol>tail</li></ol>",
            "<ul><li><p>a</p><ul><li>b</li></ul>tail</li></ul>",
            "<ul><li><code>a</code><ul><li>b</li></ul>tail</li></ul>",
        ):
            with self.subTest(body=body):
                self._assert_tail_paragraph(body)

    def test_inline_elements_after_nested_list_stay_in_parent_item(self) -> None:
        for body in (
            "<ul><li>a<ul><li>b</li></ul><code>tail</code></li></ul>",
            "<ul><li>a<ul><li>b</li></ul><strong>tail</strong></li></ul>",
            "<ul><li>a<ul><li>b</li></ul><span>tail</span></li></ul>",
            "<ul><li>a<ul><li>b</li></ul><br>tail</li></ul>",
        ):
            with self.subTest(body=body):
                self._assert_tail_paragraph(body)

    def test_link_and_image_after_nested_list_stay_in_parent_item(self) -> None:
        link_body = '<ul><li>a<ul><li>b</li></ul><a href="/x">tail</a></li></ul>'
        link_paragraph = _direct_paragraphs(self._rendered(link_body).find("li"))[-1]
        link = link_paragraph.find("a")
        self.assertIsNotNone(link)
        self.assertEqual(link.get("href"), self.crawl_docs.BASE_URL + "/x")
        self.assertEqual(link.get_text(strip=True), "tail")

        image_body = '<ul><li>a<ul><li>b</li></ul><img src="/x.png" alt="tail"></li></ul>'
        image_paragraph = _direct_paragraphs(self._rendered(image_body).find("li"))[-1]
        image = image_paragraph.find("img")
        self.assertIsNotNone(image)
        self.assertEqual(image.get("src"), self.crawl_docs.BASE_URL + "/x.png")
        self.assertEqual(image.get("alt"), "tail")

    def test_deep_nested_list_keeps_each_parent_tail(self) -> None:
        body = "<ul><li>a<ul><li>b<ul><li>c</li></ul>mid</li></ul>tail</li></ul>"
        outer = self._rendered(body).find("li")
        nested = outer.find("ul")
        nested_item = nested.find("li")
        self.assertEqual(nested_item.find("ul").find("li").get_text(strip=True), "c")
        self.assertEqual(
            [p.get_text(strip=True) for p in _direct_paragraphs(nested_item)],
            ["b", "mid"],
        )
        self.assertEqual(
            [p.get_text(strip=True) for p in _direct_paragraphs(outer)],
            ["a", "tail"],
        )

    def test_nested_list_in_blockquote_and_div_keeps_tail(self) -> None:
        for body in (
            "<blockquote><ul><li>a<ul><li>b</li></ul>tail</li></ul></blockquote>",
            "<ul><li><div>a<ul><li>b</li></ul>tail</div></li></ul>",
        ):
            with self.subTest(body=body):
                self._assert_tail_paragraph(body)

    def test_comment_between_nested_list_and_text_is_skipped(self) -> None:
        body = "<ul><li>a<ul><li>b</li></ul><!-- note -->tail</li></ul>"
        self._assert_tail_paragraph(body)

    def test_plain_list_page_does_not_take_the_fast_path(self) -> None:
        body = "<ul><li>a<ul><li>b</li></ul>tail</li></ul>"
        with mock.patch.object(
            self.crawl_docs.markdownify,
            "markdownify",
            side_effect=AssertionError("list page bypassed GuideConverter"),
        ):
            content = self.crawl_docs._convert_guide(body)
        self.assertEqual(content, "- a\n  - b\n\n  tail")

    def test_nested_list_at_end_of_item_is_unchanged(self) -> None:
        for body in (
            "<ul><li>a<ul><li>b</li></ul></li></ul>",
            "<ul><li>a<ul><li>b</li></ul>  \n</li></ul>",
            "<ul><li>a<ul><li>b</li></ul><br></li></ul>",
        ):
            with self.subTest(body=body):
                self.assertEqual(self._markdown(body), "- a\n  - b")

    def test_adjacent_nested_lists_are_unchanged(self) -> None:
        body = "<ul><li>a<ul><li>b</li></ul><ul><li>c</li></ul></li></ul>"
        self.assertEqual(self._markdown(body), "- a\n  - b\n  - c")

    def test_empty_inline_siblings_between_nested_lists_stay_tight(self) -> None:
        for body, expected in (
            (
                "<ul><li>a<ul><li>b</li></ul><span></span><ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n  - c",
            ),
            (
                '<ul><li>a<ul><li>b</li></ul><a id="x"></a><ul><li>c</li></ul></li></ul>',
                "- a\n  - b\n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><span> </span><ul><li>c</li></ul></li></ul>",
                "- a\n  - b \n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><br><ul><li>c</li></ul></li></ul>",
                "- a\n  - b  \n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><span><br></span><ul><li>c</li></ul></li></ul>",
                "- a\n  - b  \n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><p></p><ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><div></div><ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><pre></pre><ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n  - c",
            ),
            (
                '<ul><li>a<ul><li>b</li></ul><img src=""><ul><li>c</li></ul></li></ul>',
                "- a\n  - b![]()\n  - c",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><video></video><ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n  - c",
            ),
            (
                '<ul><li>a<ul><li>b</li></ul><a href="/x"></a><ul><li>c</li></ul></li></ul>',
                "- a\n  - b\n  - c",
            ),
        ):
            with self.subTest(body=body):
                self.assertEqual(self._markdown(body), expected)

    def test_empty_inline_before_tail_still_separates_tail(self) -> None:
        for body in (
            "<ul><li>a<ul><li>b</li></ul><span></span>tail</li></ul>",
            '<ul><li>a<ul><li>b</li></ul><a href="/x"></a>tail</li></ul>',
            "<ul><li>a<ul><li>b</li></ul><br>tail</li></ul>",
        ):
            with self.subTest(body=body):
                self._assert_tail_paragraph(body)

    def test_media_inline_between_nested_lists_still_separates(self) -> None:
        for body, expected in (
            (
                '<ul><li>a<ul><li>b</li></ul><span><img src="/x.png" alt="t"></span>'
                "<ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n\n  ![t](https://help.aliyun.com/x.png)\n  - c",
            ),
            (
                '<ul><li>a<ul><li>b</li></ul><video src="/v.mp4"></video>'
                "<ul><li>c</li></ul></li></ul>",
                "- a\n  - b\n\n  [](/v.mp4)\n  - c",
            ),
        ):
            with self.subTest(body=body):
                self.assertEqual(self._markdown(body), expected)

    def test_block_siblings_after_nested_list_are_unchanged(self) -> None:
        for body, expected in (
            (
                "<ul><li>a<ul><li>b</li></ul><p>tail</p></li></ul>",
                "- a\n  - b\n\n  tail",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><div>tail</div></li></ul>",
                "- a\n  - b\n\n  tail",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><pre><code>tail</code></pre></li></ul>",
                "- a\n  - b\n\n  ```\n  tail\n  ```",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><blockquote>tail</blockquote></li></ul>",
                "- a\n  - b\n  > tail",
            ),
            (
                "<ul><li>a<ul><li>b</li></ul><h4>tail</h4></li></ul>",
                "- a\n  - b\n\n  #### tail",
            ),
        ):
            with self.subTest(body=body):
                self.assertEqual(self._markdown(body), expected)

    def test_top_level_list_and_plain_list_are_unchanged(self) -> None:
        self.assertEqual(
            self._markdown("<ul><li>a</li></ul>tail"), "- a\n\ntail"
        )
        self.assertEqual(
            self._markdown("<ul><li>a</li><li>b</li></ul>"), "- a\n- b"
        )


if __name__ == "__main__":
    unittest.main()
