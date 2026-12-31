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
"""Bold warning labels must close before inline elements that follow them."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import test_crawl_docs as support  # noqa: E402


def _page(body: str) -> str:
    return f'<h1>Guide</h1><div class="markdown-body">{body}</div>'


class BoldLabelInlineMarkdownTests(unittest.TestCase):
    """Check the saved Markdown with the real converter when it is installed."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()
        if not hasattr(cls.crawl_docs.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("requires markdownify and beautifulsoup4")

    def _content(self, body: str) -> str:
        return self.crawl_docs.extract_markdown(_page(body), "/x")["content"]

    def _assert_content(self, cases) -> None:
        for markup, expected in cases:
            with self.subTest(markup=markup):
                self.assertIn(expected, self._content(markup))

    def test_inline_wrappers_after_bold_label_get_a_separator(self) -> None:
        for tag in (
            "span", "em", "i", "b", "strong", "u", "mark", "label",
            "small", "font", "ins", "abbr", "cite", "var", "time",
        ):
            with self.subTest(tag=tag):
                content = self._content(f"<p><strong>Note:</strong><{tag}>Restart.</{tag}></p>")
                self.assertNotIn("**Note:**Restart", content)
                self.assertIn("**Note:** ", content)
                self.assertIn("Restart.", content)

    def test_emphasis_after_bold_label_keeps_both_markers(self) -> None:
        self._assert_content((
            ("<p><strong>Note:</strong><em>Restart.</em></p>", "**Note:** *Restart.*"),
            ("<p><strong>Note:</strong><b>Restart.</b></p>", "**Note:** **Restart.**"),
            ("<p><b>注意：</b><span><em>重启</em></span></p>", "**注意：** *重启*"),
            (
                '<p><strong>Note:</strong><em><img src="/a.png" alt="x"></em></p>',
                "**Note:** *![x](https://help.aliyun.com/a.png)*",
            ),
            ("<p><strong>Note:</strong><em> Restart.</em></p>", "**Note:** *Restart.*"),
            ("<p><strong>Note:</strong><b> Restart.</b></p>", "**Note:** **Restart.**"),
            ("<p><strong>Note:</strong><span><em> Restart.</em></span></p>", "**Note:** *Restart.*"),
        ))

    def test_punctuation_leading_inline_elements_keep_tight_spacing(self) -> None:
        self._assert_content((
            ("<p><strong>Note:</strong><code>foo</code></p>", "**Note:**`foo`"),
            (
                '<p><strong>Note:</strong><a href="/x">foo</a></p>',
                "**Note:**[foo](https://help.aliyun.com/x)",
            ),
            (
                '<p><strong>Note:</strong><img src="/a.png" alt="x"></p>',
                "**Note:**![x](https://help.aliyun.com/a.png)",
            ),
            ("<p><strong>Note:</strong><sup>2</sup></p>", "**Note:**<sup>2</sup>"),
            ("<p><strong>Note:</strong><del>old</del></p>", "**Note:**~~old~~"),
            (
                "<p><strong>Note:</strong><span><code>foo</code></span></p>",
                "**Note:**`foo`",
            ),
        ))

    def test_comments_and_empty_wrappers_are_skipped(self) -> None:
        for markup in (
            "<p><strong>Note:</strong><!-- note -->Restart.</p>",
            "<p><strong>Note:</strong><span></span>Restart.</p>",
            "<p><strong>Note:</strong><span> </span>Restart.</p>",
            "<p><strong>Note:</strong><em></em>Restart.</p>",
            "<p><strong>Note:</strong><em></em> Restart.</p>",
        ):
            with self.subTest(markup=markup):
                content = self._content(markup)
                self.assertNotIn("**Note:**  ", content)
                self.assertIn("**Note:** Restart.", content)
        self.assertIn("**Note:**`foo`", self._content(
            "<p><strong>Note:</strong><em></em><code>foo</code></p>"
        ))

    def test_wrapped_bold_labels_use_the_wrapper_following_content(self) -> None:
        self._assert_content((
            ("<p><span><strong>Note:</strong></span>Restart.</p>", "**Note:** Restart."),
            ("<p><span><strong>Note:</strong></span><em>Restart.</em></p>", "**Note:** *Restart.*"),
            ("<p><u><b>Note:</b></u>Restart.</p>", "**Note:** Restart."),
            (
                "<p><strong>Note:</strong><span><b>Warning:</b></span>Restart.</p>",
                "**Note:** **Warning:** Restart.",
            ),
            (
                "<p><span><strong>Note:</strong></span><code>foo</code></p>",
                "**Note:**`foo`",
            ),
        ))

    def test_anchor_without_href_renders_its_content(self) -> None:
        self._assert_content((
            ('<p><strong>Note:</strong><a name="x">Restart.</a></p>', "**Note:** Restart."),
            ('<p><strong>Note:</strong><a name="x"></a>Restart.</p>', "**Note:** Restart."),
            ('<p><a name="x"><strong>Note:</strong></a>Restart.</p>', "**Note:** Restart."),
            ('<p><strong>Note:</strong><a name="x"><code>foo</code></a></p>', "**Note:**`foo`"),
            ('<p><strong>Note:</strong><a name="x"> Restart.</a></p>', "**Note:** Restart."),
            ('<p><strong>Note:</strong><a name="x">\nRestart.</a></p>', "**Note:** Restart."),
            ('<p><strong>Note:</strong><a name="x"> </a>Restart.</p>', "**Note:** Restart."),
            ('<p><a name="x"><strong>Note:</strong> </a>Restart.</p>', "**Note:** Restart."),
        ))
        for markup in (
            '<p><a name="x"><span><strong>Note:</strong> </span>Restart.</a></p>',
            '<p><a name="x"><span><span><strong>Note:</strong> </span></span>Restart.</a></p>',
            '<p><a name="x"><span><strong>Note:</strong>  </span>Restart.</a></p>',
            '<p><a name="x"><span><strong>Note:</strong> </span><span>Restart.</span></a></p>',
        ):
            with self.subTest(markup=markup):
                self.assertIn("**Note:** Restart.", self._content(markup))

    def test_processing_instructions_stay_visible_text(self) -> None:
        content = self._content(
            '<p><strong>Note:</strong><?xml version="1.0"?><code>foo</code></p>'
        )
        self.assertIn('**Note:** xml version="1.0"?`foo`', content)

    def test_bold_label_inside_link_and_table_cell(self) -> None:
        content = self._content(
            '<p><a href="/x"><strong>Note:</strong><span>Restart.</span></a></p>'
            "<table><tr><th>Step</th></tr>"
            "<tr><td><strong>Note:</strong><span>Restart.</span></td></tr></table>"
        )
        self.assertIn("[**Note:** Restart.](https://help.aliyun.com/x)", content)
        self.assertIn("| **Note:** Restart. |", content)

    def test_heading_and_pre_labels_are_unchanged(self) -> None:
        content = self._content(
            "<h2><b>步骤：</b><span>配置</span></h2>"
            "<pre><b>Label:</b><span>value</span></pre>"
        )
        self.assertIn("## 步骤：配置", content.splitlines())
        self.assertIn("Label:value", content)

    def test_rendered_markdown_keeps_the_bold_label(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        content = self._content(
            "<p><strong>Note:</strong><span>Restart.</span></p>"
            "<p><strong>Note:</strong><em>Restart.</em></p>"
            "<p><strong>Note:</strong><b>Restart.</b></p>"
            "<p><span><strong>Note:</strong></span>Restart.</p>"
            '<p><strong>Note:</strong><a name="x">Restart.</a></p>'
            "<p><strong>Note:</strong><em> Restart.</em></p>"
            "<p><strong>Note:</strong><b> Restart.</b></p>"
            "<p><strong>Note:</strong><span><em> Restart.</em></span></p>"
            '<p><strong>Note:</strong><a name="x"> Restart.</a></p>'
            '<p><strong>Note:</strong><a name="x">\nRestart.</a></p>'
            '<p><strong>Note:</strong><a name="x"> </a>Restart.</p>'
            '<p><a name="x"><strong>Note:</strong> </a>Restart.</p>'
        )
        rendered = MarkdownIt("commonmark").render(content)
        self.assertNotIn("**Note:**", rendered)
        self.assertEqual(rendered.count("<strong>Note:</strong>"), 12)
        self.assertIn("<em>Restart.</em>", rendered)
        self.assertIn("<strong>Restart.</strong>", rendered)


if __name__ == "__main__":
    unittest.main()
