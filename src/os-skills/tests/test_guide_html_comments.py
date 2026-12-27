"""Offline regression tests for copyable guide commands across HTML comments."""

import importlib.util
import unittest
from itertools import product
from pathlib import Path

try:
    from bs4 import BeautifulSoup, Comment
except ImportError:
    BeautifulSoup = Comment = None

try:
    from markdown_it import MarkdownIt
except ImportError:
    MarkdownIt = None

SPEC = importlib.util.spec_from_file_location(
    "crawl_docs",
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py",
)
crawl_docs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(crawl_docs)


def _can_render() -> bool:
    if BeautifulSoup is None or MarkdownIt is None:
        return False
    for name in ("markdownify", "requests"):
        try:
            __import__(name)
        except ImportError:
            return False
    return True


@unittest.skipUnless(
    _can_render(),
    "requires beautifulsoup4, markdownify, markdown-it-py and requests",
)
class GuideCommentRenderingTests(unittest.TestCase):
    """Read the text a user can copy after CommonMark parses the delimiters."""

    def _render(self, body: str) -> BeautifulSoup:
        html = f'<div class="markdown-body">{body}</div>'
        page = crawl_docs.extract_markdown(html, "/faq")
        self.assertIsNotNone(page)
        rendered = MarkdownIt("commonmark").enable("table").render(page["content"])
        return BeautifulSoup(rendered, "html.parser")

    def test_comments_match_directly_adjacent_command_fragments(self) -> None:
        for gap in (
            "",
            "<!---->",
            "<!-- split -->",
            "<!-- first --><!-- second -->",
            "<!--\n<code>hidden</code>\n-->",
        ):
            with self.subTest(gap=gap):
                page = self._render(
                    f"<p>Run <code>--</code>{gap}<code>help</code>.</p>"
                )
                self.assertEqual([c.text for c in page.find_all("code")], ["--help"])
                self.assertEqual(page.p.text, "Run --help.")

    def test_three_fragments_keep_markup_order_and_quoted_spaces(self) -> None:
        page = self._render(
            '<p><code>printf "</code><!-- a --><code><span>a  </span></code>'
            '<!-- b --><!-- c --><code>b"</code></p>'
        )
        self.assertEqual([c.text for c in page.find_all("code")], ['printf "a  b"'])

    def test_keys_and_sample_output_keep_separate_spans(self) -> None:
        tags = ("code", "kbd", "samp")
        for left, right in product(tags, repeat=2):
            if left == right == "code":
                continue
            with self.subTest(left=left, right=right):
                page = self._render(
                    f"<p><{left}>Ctrl</{left}><!-- a --><!-- b -->"
                    f"<{right}>K</{right}></p>"
                )
                self.assertEqual([c.text for c in page.find_all("code")], ["Ctrl", "K"])
                self.assertEqual(page.p.text, "Ctrl K")

    def test_command_run_restarts_after_a_key(self) -> None:
        page = self._render(
            "<code>--</code><!-- a --><code>help</code><!-- b -->"
            "<kbd>Enter</kbd><!-- c --><code>p</code><!-- d --><code>wd</code>"
        )
        self.assertEqual(
            [c.text for c in page.find_all("code")], ["--help", "Enter", "pwd"]
        )

    def test_link_label_keeps_brackets_and_destination(self) -> None:
        page = self._render(
            '<a href="/faq?q=1&amp;x=2#cli">[CLI] '
            "<code>--</code><!-- a --><code>help</code></a>"
        )
        self.assertEqual(page.a.code.text, "--help")
        self.assertEqual(page.a.text, "[CLI] --help")
        self.assertEqual(page.a["href"], "https://help.aliyun.com/faq?q=1&x=2#cli")

    def test_pipeline_stays_in_one_table_cell(self) -> None:
        page = self._render(
            "<table><tr><th>Command</th></tr><tr><td>"
            "<code>ls | </code><!-- split --><code>sort</code></td></tr></table>"
        )
        self.assertEqual(len(page.find_all("td")), 1)
        self.assertEqual(page.td.code.text, "ls | sort")

    def test_backticks_and_multiline_code_remain_literal(self) -> None:
        page = self._render(
            "<p>Use `<code>foo``bar</code><!-- a --><code>baz</code>.</p>"
            "<p><code>line\n</code><!-- b --><code>next</code></p>"
            "<p><code>&lt;!-- literal --&gt;</code></p>"
        )
        self.assertEqual(
            [c.text for c in page.find_all("code")],
            ["foo``barbaz", "line next", "<!-- literal -->"],
        )
        self.assertEqual(page.p.text, "Use `foo``barbaz.")

    def test_comments_do_not_cancel_separators(self) -> None:
        for gap in (" ", "\n", "+", " or ", "<br>", '<img src="/icon" alt="or">'):
            with self.subTest(gap=gap):
                page = self._render(
                    f"<p><code>a</code><!-- x -->{gap}<!-- y --><code>b</code></p>"
                )
                self.assertEqual([c.text for c in page.find_all("code")], ["a", "b"])
                if gap == "<br>":
                    self.assertIsNotNone(page.br)
                elif gap.startswith("<img"):
                    self.assertEqual(page.img["alt"], "or")
                else:
                    self.assertEqual(page.p.text, f"a{gap}b")


@unittest.skipUnless(BeautifulSoup is not None, "requires beautifulsoup4")
class GuideCommentDomTests(unittest.TestCase):
    def test_merge_preserves_children_and_leaves_comments_in_place(self) -> None:
        soup = BeautifulSoup(
            "<p><code>--</code><!-- note --><code><span>help</span></code></p>",
            "html.parser",
        )
        span = soup.span
        note = soup.find(string=lambda node: isinstance(node, Comment))
        crawl_docs._normalize_inline_code(soup)
        self.assertEqual(len(soup.find_all("code")), 1)
        self.assertIs(soup.code.span, span)
        self.assertIs(soup.code.next_sibling, note)

    def test_only_comment_nodes_are_transparent(self) -> None:
        for gap in (
            "&lt;!-- split --&gt;",
            "<![CDATA[text]]>",
            "<?data?>",
            "<span></span>",
        ):
            with self.subTest(gap=gap):
                html = f"<code>a</code>{gap}<code>b</code>"
                soup = BeautifulSoup(html, "html.parser")
                before = str(soup)
                crawl_docs._normalize_inline_code(soup)
                self.assertEqual(str(soup), before)

    def test_pre_and_parent_boundaries_stay_intact(self) -> None:
        soup = BeautifulSoup(
            "<pre><code>a</code><!-- x --><code>b</code>"
            "<kbd>Ctrl</kbd><!-- y --><kbd>K</kbd></pre>"
            "<p><code>a</code><!-- x --></p><p><!-- y --><code>b</code></p>"
            '<code>a</code><!-- x --><a href="/faq"><code>b</code></a>'
            "<!-- y --><code>c</code>",
            "html.parser",
        )
        before = str(soup)
        crawl_docs._normalize_inline_code(soup)
        self.assertEqual(str(soup), before)


if __name__ == "__main__":
    unittest.main()
