"""Offline checks for plain page titles saved as Markdown cache headings."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import check_docs
    import crawl_docs


PAGE = {
    "content": "[Guide](/guide)\n\n```sh\nprintf '%s' '<PATH>'\n```",
    "full_url": "https://example.org/guide?a=1&b=2",
    "last_modified": "2026-12-01",
}


def _save(page: dict) -> str:
    with patch.object(crawl_docs, "_write_text_atomic") as write:
        saved = crawl_docs.save_markdown_file(page, "faq.md")
    write.assert_called_once_with("faq.md", saved)
    return saved


class SavedHeadingTests(unittest.TestCase):
    def test_saving_twice_escapes_only_the_heading_once(self) -> None:
        page = dict(PAGE, title="Set <PATH> and &copy;")
        original = page.copy()
        for _ in range(2):
            saved = _save(page)
            lines = saved.splitlines()
            self.assertEqual(lines[0], "# Set &lt;PATH&gt; and &amp;copy;")
            self.assertEqual(lines[1], "")
            self.assertTrue(lines[2].startswith("> **爬取时间**: "))
            self.assertEqual(lines[3], f"> **原文链接**: {PAGE['full_url']}")
            self.assertEqual(lines[4], f"> **文档更新**: {PAGE['last_modified']}")
            self.assertTrue(saved.endswith(f"\n\n---\n\n{PAGE['content']}\n"))
            self.assertEqual(page, original)

    def test_plain_headings_are_byte_for_byte_unchanged(self) -> None:
        for title in ("Release notes", "安装指南 - C++", "C#", "©", 'Use "ws-ckpt"'):
            with self.subTest(title=title):
                first_line = _save(dict(PAGE, title=title)).splitlines()[0]
                self.assertEqual(first_line, "# " + title)

    def test_multiline_input_cannot_split_the_cache_header(self) -> None:
        saved = _save(dict(PAGE, title="\tSet\r\n<PATH>\n\n# Next "))
        lines = saved.splitlines()
        self.assertEqual(lines[:2], ["# Set &lt;PATH&gt; # Next", ""])
        path = Mock(spec=Path)
        path.is_symlink.return_value = False
        path.is_junction = Mock(return_value=False)
        path.is_file.return_value = True
        path.open.return_value = io.StringIO(saved)
        stamp = datetime.fromisoformat(lines[2].split(": ", 1)[1])
        self.assertEqual(check_docs.get_crawl_time(path), stamp)

    def test_invalid_title_never_reaches_the_writer(self) -> None:
        cases = ({}, {"title": None}, {"title": ""}, {"title": " \t\n"}, {"title": 42})
        for fields in cases:
            with self.subTest(fields=fields), patch.object(
                crawl_docs, "_write_text_atomic"
            ) as write:
                with self.assertRaisesRegex(ValueError, "Markdown title is empty"):
                    crawl_docs.save_markdown_file({**PAGE, **fields}, "faq.md")
                write.assert_not_called()


class RenderedHeadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            from markdown_it import MarkdownIt

            crawl_docs._load_crawl_dependencies()
        except ImportError as exc:
            raise unittest.SkipTest(str(exc)) from exc
        cls.markdown = MarkdownIt("commonmark")

    def _assert_rendered(self, saved: str, title: str, body: str | None = None) -> None:
        view = crawl_docs.BeautifulSoup(self.markdown.render(saved), "html.parser")
        self.assertEqual([h.get_text() for h in view.find_all("h1")], [title])
        self.assertIsNone(view.h1.find(True), "plain title produced inline markup")
        if body is not None:
            self.assertEqual(view.find_all("p")[-1].get_text(), body)

    def test_title_and_body_show_the_same_literals(self) -> None:
        for source, expected in (
            ("Set &lt;PATH&gt; and &amp;copy;", "Set <PATH> and &copy;"),
            ("Use &lt;your region&gt; &amp;#65;", "Use <your region> &#65;"),
            ("&amp;#x41; &copy; &amp;lt;", "&#x41; © &lt;"),
        ):
            with self.subTest(source=source):
                html = (
                    f'<h1>{source}</h1><div class="markdown-body"><p>{source}</p></div>'
                )
                page = crawl_docs.extract_markdown(html, "/faq")
                self.assertEqual(page["title"], expected)
                self._assert_rendered(_save(page), expected, expected)

    def test_heading_priority_and_site_suffix(self) -> None:
        head = "<title>Set &lt;ID&gt; - Alibaba Cloud Linux</title>"
        for source, expected in (
            (head + "<h1>Use - <code>&lt;PATH&gt;</code></h1>", "Use - <PATH>"),
            (head + "<h1>\t</h1><h1>Next &amp;copy;</h1>", "Next &copy;"),
            (head + "<h1> </h1>", "Set <ID>"),
            ("<title>Count &amp;#65;</title>", "Count &#65;"),
            ("<title> - Alibaba Cloud Linux</title>", "未知标题"),
        ):
            with self.subTest(source=source):
                html = source + '<div class="markdown-body"><p>Body</p></div>'
                page = crawl_docs.extract_markdown(html, "/faq")
                self.assertEqual(page["title"], expected)
                self._assert_rendered(_save(page), expected, "Body")

    def test_markdown_delimiters_are_literal(self) -> None:
        for title in (
            "**bold** and _name_",
            "`<PATH>` and [docs](url)",
            r"\`cmd\` and \[arg\]",
            r"\<ID> \*literal\* ![icon](url)",
            "C# #",
            "Run ###",
            "###",
        ):
            with self.subTest(title=title):
                self._assert_rendered(_save(dict(PAGE, title=title)), title)

    def test_summary_keeps_plain_text_while_markdown_is_escaped(self) -> None:
        html = '<h1>Set &lt;ID&gt; &amp;copy;</h1><div class="markdown-body">OK</div>'
        with (
            patch.object(crawl_docs, "DOC_URLS", [("faq", "/faq")]),
            patch.object(crawl_docs, "get_page_content", return_value=html),
            patch.object(crawl_docs, "_write_text_atomic") as write,
            patch.object(crawl_docs.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            summary = crawl_docs.crawl_all_docs(Path("cache"))
        files = {path.name: text for (path, text), _ in write.call_args_list}
        self.assertEqual(json.loads(files["crawl_summary.json"]), summary)
        self.assertEqual(summary["results"][0]["title"], "Set <ID> &copy;")
        self._assert_rendered(files["faq.md"], "Set <ID> &copy;", "OK")


if __name__ == "__main__":
    unittest.main()
