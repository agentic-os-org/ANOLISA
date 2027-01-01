#!/usr/bin/env python3
"""Regression tests for fenced code blocks and brackets in crawl_docs.py."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py"
)


def _load_crawl_docs():
    injected = {}
    for mod_name, attrs in (
        ("markdownify", {}),
        ("requests", {}),
        ("bs4", {"BeautifulSoup": object}),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for key, val in attrs.items():
                setattr(stub, key, val)
            sys.modules[mod_name] = stub
            injected[mod_name] = stub
    try:
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_code", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for mod_name in injected:
            sys.modules.pop(mod_name, None)


class TestCrawlDocsCodeBlocksAndBrackets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def test_numbered_list_after_paragraph(self) -> None:
        for start in (3, 10):
            with self.subTest(start=start):
                doc = f"Continue here.\n\n{start}. Install"
                self.assertEqual(self.crawl_docs.post_process_markdown(doc), doc)

    def test_prose_placeholders_remain_visible_in_commonmark(self) -> None:
        try:
            for package in ('markdownify', 'requests', 'bs4'):
                importlib.import_module(package)
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest('Requires crawler dependencies and markdown-it-py')

        crawler = _load_crawl_docs()
        markdown = MarkdownIt().enable('table')
        plain = '&lt;instance-id&gt;'
        literal = '`&lt;ID&gt;`'
        multi = '&lt;your region&gt;'
        for body, expected_code in (
            (f'<p>Replace &lt;region&gt; and {plain}.</p>', None),
            (f'<p>Set {multi} first.</p>', None),
            (f'<p><a href="/help">Set {multi}</a></p>', None),
            (f'<p>Use <code>&lt;home dir&gt;</code> in {multi}.</p>', '&lt;home dir&gt;'),
            (f'<p>Use `&lt;home dir&gt;` in {multi}.</p>', '&lt;home dir&gt;'),
            (f'<table><tr><th>Option</th></tr><tr><td>{multi}</td></tr></table>', None),
            (f'<p>Pass <code>&lt;region&gt;</code> as {plain}.</p>',
             '&lt;region&gt;'),
            (f'<p><a href="/help">Set {plain}</a></p>', None),
            (f'<p>Pass {literal} as {plain}.</p>', '&lt;ID&gt;'),
            (f'<p><a href="/help">Use {literal} as {plain}</a></p>',
             '&lt;ID&gt;'),
            (f'<table><tr><th>Option</th></tr>'
             f'<tr><td>Use {literal} as {plain}.</td></tr></table>',
             '&lt;ID&gt;'),
        ):
            with self.subTest(body=body):
                html = f'<div class="markdown-body">{body}</div>'
                content = crawler.extract_markdown(html, '/guide')['content']
                rendered = markdown.render(content)
                self.assertIn(multi if multi in body else plain, rendered)
                if expected_code is not None:
                    self.assertIn(f'<code>{expected_code}</code>', rendered)

    def test_literal_markup_in_prose_stays_visible(self) -> None:
        try:
            for package in ("markdownify", "requests", "bs4"):
                importlib.import_module(package)
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("Requires crawler dependencies and markdown-it-py")

        crawler = _load_crawl_docs()
        markdown = MarkdownIt().enable("table")
        for body, expected in (
            ("<p>Use &lt;br&gt; here.</p>", "Use <br> here."),
            ('<a href="/doc">Type &lt;br&gt;</a>', "Type <br>"),
            ("<table><tr><td>&lt;br&gt;</td></tr></table>", "<br>"),
            ("<p><code>&lt;br&gt;</code></p>", "<br>"),
            ("<p>Keep &lt;!-- note --&gt; here.</p>", "Keep <!-- note --> here."),
            ('<p>&lt;?xml version="1.0"?&gt;</p>', '<?xml version="1.0"?>'),
            ('<a href="/doc">Use &lt;item id="a"&gt;</a>', 'Use <item id="a">'),
            ("<table><tr><td>&lt;option/&gt;</td></tr></table>", "<option/>"),
            ('<p><code>&lt;item id="a"&gt;</code></p>', '<item id="a">'),
            ("<p>Read<!-- omit --> <b>this</b>.</p>", "Read this."),
        ):
            with self.subTest(body=body):
                page = f'<div class="markdown-body">{body}</div>'
                content = crawler.extract_markdown(page, "/guide")["content"]
                view = BeautifulSoup(markdown.render(content), "html.parser")
                self.assertEqual(view.get_text().strip(), expected)

    def test_html_list_start_survives_commonmark(self) -> None:
        try:
            for package in ('markdownify', 'requests', 'bs4'):
                importlib.import_module(package)
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("Requires crawler dependencies and markdown-it-py")

        crawler = _load_crawl_docs()
        for start in (1, 3, 10):
            with self.subTest(start=start):
                html = (
                    '<div class="markdown-body"><p>Continue here.</p>'
                    f'<ol start="{start}"><li>Install</li><li>Run</li></ol>'
                    "<ul><li>Check</li></ul></div>"
                )
                content = crawler.extract_markdown(html, "/guide")["content"]
                tokens = MarkdownIt().parse(content)
                lists = [t for t in tokens if t.type == "ordered_list_open"]
                self.assertEqual(len(lists), 1)
                self.assertEqual(lists[0].attrGet("start") or 1, start)
                self.assertIn("bullet_list_open", [t.type for t in tokens])


    def test_paragraph_markers_do_not_consume_following_steps(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
            for package in ("markdownify", "requests"):
                importlib.import_module(package)
        except ImportError:
            self.skipTest("Requires crawler dependencies and markdown-it-py")

        crawler = _load_crawl_docs()
        markdown = MarkdownIt("commonmark")
        for text in ("~~~", "~~~~sh", "---", "-- -", "~~", "--flag"):
            with self.subTest(text=text):
                html = f'<div class="markdown-body"><p>{text}</p><h2>Next</h2></div>'
                content = crawler.extract_markdown(html, "/guide")["content"]
                view = BeautifulSoup(markdown.render(content), "html.parser")
                self.assertEqual([tag.name for tag in view.find_all()], ["p", "h2"])
                self.assertEqual(view.p.get_text(), text)
                self.assertEqual(view.h2.get_text(), "Next")

        for line in ("--", "=", "===", "== value"):
            with self.subTest(line=line):
                html = f'<div class="markdown-body"><p>Enter<br>{line}</p></div>'
                content = crawler.extract_markdown(html, "/guide")["content"]
                view = BeautifulSoup(markdown.render(content), "html.parser")
                self.assertIsNotNone(view.p)
                self.assertEqual(view.p.get_text(), "Enter\n" + line)

        html = (
            '<div class="markdown-body"><p>Enter<br>~~~sh<br>---</p>'
            '<hr><pre><code>~~~sh\n---\n</code></pre></div>'
        )
        content = crawler.extract_markdown(html, "/guide")["content"]
        view = BeautifulSoup(markdown.render(content), "html.parser")
        self.assertEqual(view.p.get_text(), "Enter\n~~~sh\n---")
        self.assertEqual(len(view.find_all("hr")), 1)
        self.assertEqual(view.pre.code.get_text(), "~~~sh\n---\n")

    def test_bare_quote_text_keeps_literal_markers_and_nested_blocks(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt

            for package in ("markdownify", "requests"):
                importlib.import_module(package)
        except ImportError:
            self.skipTest("Requires crawler dependencies and markdown-it-py")

        crawler = _load_crawl_docs()
        markdown = MarkdownIt("commonmark")
        for source, literal in (
            ("# systemctl restart", "# systemctl restart"),
            ("1. literal", "1. literal"),
            ("<span>~</span><!-- split -->~~", "~~~"),
            ("&gt; output", "> output"),
            ("[note]: /local", "[note]: /local"),
        ):
            with self.subTest(source=source):
                page = f'<div class="markdown-body"><blockquote>{source}<br>Next</blockquote></div>'
                result = crawler.extract_markdown(page, "/guide")
                quote = BeautifulSoup(
                    markdown.render(result["content"]), "html.parser"
                ).blockquote
                self.assertEqual(quote.get_text().strip(), literal + "\nNext")
                self.assertEqual([tag.name for tag in quote.find_all()], ["p", "br"])

        page = (
            '<div class="markdown-body"><blockquote><h2>Steps</h2>'
            "<ol><li>Run</li></ol><pre># example</pre></blockquote></div>"
        )
        result = crawler.extract_markdown(page, "/guide")
        quote = BeautifulSoup(
            markdown.render(result["content"]), "html.parser"
        ).blockquote
        self.assertEqual(quote.h2.get_text(), "Steps")
        self.assertEqual(quote.ol.li.get_text(), "Run")
        self.assertEqual(quote.pre.code.get_text().strip(), "# example")

    def test_literal_list_item_markers_keep_their_text_and_link(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
            for package in ("markdownify", "requests"):
                importlib.import_module(package)
        except ImportError:
            self.skipTest("Requires crawler dependencies and markdown-it-py")

        crawler = _load_crawl_docs()
        markdown = MarkdownIt("commonmark")
        for tag in ("ul", "ol"):
            for marker in ("~~~sh", "---", "-- -", "===", "1. Step", "# Note"):
                with self.subTest(tag=tag, marker=marker):
                    html = (
                        f'<div class="markdown-body"><{tag}><li>{marker}</li>'
                        f"<li>Enter<br><span>{marker[0]}</span>{marker[1:]}<br>"
                        f'<a href="/next">Next</a></li></{tag}></div>'
                    )
                    content = crawler.extract_markdown(html, "/guide")["content"]
                    view = BeautifulSoup(markdown.render(content), "html.parser")
                    self.assertEqual(
                        [item.get_text() for item in view.find_all("li")],
                        [marker, f"Enter\n{marker}\nNext"],
                    )
                    self.assertEqual(view.li.parent.name, tag)
                    self.assertIsNotNone(view.select_one("li > a"))
                    self.assertEqual(view.a["href"], crawler.BASE_URL + "/next")

        with self.subTest(case="real blocks"):
            html = (
                '<div class="markdown-body"><ul><li>~~~<ul><li>Child</li></ul>'
                '<hr><pre><code>~~~sh\n---\n</code></pre></li></ul></div>'
            )
            content = crawler.extract_markdown(html, "/guide")["content"]
            view = BeautifulSoup(markdown.render(content), "html.parser")
            self.assertIsNotNone(view.select_one("li > ul > li"))
            self.assertEqual(view.li.p.get_text(), "~~~")
            self.assertEqual(view.li.ul.li.get_text(), "Child")
            self.assertIsNotNone(view.li.hr)
            self.assertEqual(view.li.pre.code.get_text(), "~~~sh\n---\n")

        with self.subTest(case="nested wrappers"):
            html = (
                '<div class="markdown-body"><ul><li>Use <span>---</span> here'
                '<br><span><mark>~</mark>~<!-- gap -->~sh<br>Next</span>'
                '</li></ul></div>'
            )
            content = crawler.extract_markdown(html, "/guide")["content"]
            self.assertIn("Use --- here", content)
            view = BeautifulSoup(markdown.render(content), "html.parser")
            self.assertEqual(view.li.get_text(), "Use --- here\n~~~sh\nNext")

    def test_fenced_shell_and_json_brackets_and_spacing_stay_intact(self) -> None:
        doc = (
            "## **示例**\n\n"
            "```bash\n"
            'if [ -f /etc/os-release ] && [ "$rc" -eq 0 ]; then\n'
            "  echo ok\n"
            "fi\n\n\n\n"
            "- keep blank lines before dash\n"
            "```\n\n"
            "~~~json\n"
            '{\n  "removed": [ ]\n}\n'
            "~~~\n"
        )
        expected = (
            "## 示例\n\n"
            "```bash\n"
            'if [ -f /etc/os-release ] && [ "$rc" -eq 0 ]; then\n'
            "  echo ok\n"
            "fi\n\n\n\n"
            "- keep blank lines before dash\n"
            "```\n\n"
            "~~~json\n"
            '{\n  "removed": [ ]\n}\n'
            "~~~\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(doc), expected)

    def test_prose_trims_markdown_links_without_corrupting_plain_brackets(self) -> None:
        raw = (
            "状态标签 [INFO ]、空槽 [ ] 与行内示例 `[keep ](url)` 保持不变，"
            "详见 [快速开始 ](https://help.aliyun.com/zh/alinux/agentic-os)。\n\n\n\n"
            "- 第一项\n\n- 第二项\n"
        )
        expected = (
            "状态标签 [INFO ]、空槽 [ ] 与行内示例 `[keep ](url)` 保持不变，"
            "详见 [快速开始](https://help.aliyun.com/zh/alinux/agentic-os)。\n\n"
            "- 第一项\n- 第二项\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_leading_code_span_does_not_open_a_fence(self) -> None:
        span = "```a `` b```"
        block = "```\n# **literal**\n```"
        raw = f"{span}\n\n## **Setup**\n\n{block}\n\n## **Next**"
        expected = f"{span}\n\n## Setup\n\n{block}\n\n## Next"
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_tilde_fence_allows_backticks_in_info(self) -> None:
        block = "~~~example `tag`\n# **literal**\n~~~"
        self.assertEqual(self.crawl_docs.post_process_markdown(block), block)

    def test_prose_preserves_escaped_brackets_and_backslash_terminated_labels(self) -> None:
        raw = (
            r"Escaped literal \[bar ](https://help.aliyun.com/zh/alinux/faq) and "
            r"backslash label [foo\ ](https://help.aliyun.com/zh/alinux/agentic-os) "
            r"stay intact, while [foo\\ ](https://help.aliyun.com/zh/alinux/tokenless) "
            r"and \\[baz ](https://help.aliyun.com/zh/alinux/agentsight) normalize."
            "\n\n```bash\n"
            r"printf '%s\n' '[keep\ ](https://example.com)' '\[lit ](https://example.com)'"
            "\n```\n"
        )
        expected = (
            r"Escaped literal \[bar ](https://help.aliyun.com/zh/alinux/faq) and "
            r"backslash label [foo\ ](https://help.aliyun.com/zh/alinux/agentic-os) "
            r"stay intact, while [foo\\](https://help.aliyun.com/zh/alinux/tokenless) "
            r"and \\[baz](https://help.aliyun.com/zh/alinux/agentsight) normalize."
            "\n\n```bash\n"
            r"printf '%s\n' '[keep\ ](https://example.com)' '\[lit ](https://example.com)'"
            "\n```\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_mixed_inline_code_and_escaped_links_keep_trailing_spaces_accurate(self) -> None:
        raw = r"See `[code ](https://example.com/code)`, \[escaped ](https://example.com/esc), [path\\\ ](https://example.com/p), and [normal ](https://example.com/n)."
        expected = r"See `[code ](https://example.com/code)`, \[escaped ](https://example.com/esc), [path\\\ ](https://example.com/p), and [normal](https://example.com/n)."
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_multiline_inline_code_protects_links_across_soft_breaks_and_fences(self) -> None:
        raw = (
            "Example `first line\n"
            "[keep inside code ](https://help.aliyun.com/zh/alinux/faq)` and [trim prose ](https://help.aliyun.com/zh/alinux/agentic-os).\n\n"
            "Unmatched `opener before collapsed list\n\n"
            "- [normalize list item ](https://help.aliyun.com/zh/alinux/tokenless) with `tail`\n\n"
            "```bash\n"
            "echo '[keep fenced ](https://help.aliyun.com/zh/alinux/agentsight)'\n"
            "```\n"
        )
        expected = (
            "Example `first line\n"
            "[keep inside code ](https://help.aliyun.com/zh/alinux/faq)` and [trim prose](https://help.aliyun.com/zh/alinux/agentic-os).\n\n"
            "Unmatched `opener before collapsed list\n"
            "- [normalize list item](https://help.aliyun.com/zh/alinux/tokenless) with `tail`\n\n"
            "```bash\n"
            "echo '[keep fenced ](https://help.aliyun.com/zh/alinux/agentsight)'\n"
            "```\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)


if __name__ == "__main__":
    unittest.main()
