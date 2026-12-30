"""Cached links must resolve against the document that was actually served."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

import test_crawl_docs as support  # noqa: E402

SITE = "https://help.aliyun.com"
BODY = (
    '<div class="markdown-body"><a href="next">1</a><a href="../up?q=1&amp;r=2#s">2</a>'
    '<a href="#tips">3</a><a href="?page=2">4</a><a href="/root">5</a>'
    '<a href="https://example.com/x">6</a><a href="mailto:a@example.com">7</a>'
    '<a href="a (b).html">8</a><img src="img.png" alt="i"></div>'
)


def _targets(page: str, query: str = "", up: str | None = None) -> list[str]:
    """Expected targets of BODY for a document at `page` + `query`."""
    directory = page[: page.rindex("/") + 1]
    up = up or directory.rstrip("/").rsplit("/", 1)[0] + "/up?q=1&r=2#s"
    site = "/".join(page.split("/")[:3])
    return [
        directory + "next",
        up,
        page + query + "#tips",
        page + "?page=2",
        site + "/root",
        "https://example.com/x",
        "mailto:a@example.com",
        f"<{directory}a%20(b).html>",
        directory + "img.png",
    ]


class CrawlDocsLinkBaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()

    def _crawl(self, pages: dict[str, tuple[str, str]]) -> tuple[dict[str, list[str]], Path]:
        """Crawl {path: (final URL, HTML)}; return the targets sent to Markdown."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        responses = {
            SITE + path: support._FakeResponse(200, html, url=final)
            for path, (final, html) in pages.items()
        }
        converted: list[str] = []

        def convert(html: str) -> str:
            converted.append(html)
            return "page text"

        output = io.StringIO()
        with (
            mock.patch.object(
                self.crawl_docs,
                "DOC_URLS",
                [(path.strip("/").replace("/", "-"), path) for path in pages],
            ),
            mock.patch.object(
                self.crawl_docs.requests, "get", side_effect=lambda url, **_kw: responses[url]
            ),
            mock.patch.object(self.crawl_docs, "_convert_guide", side_effect=convert),
            mock.patch.object(self.crawl_docs.time, "sleep"),
            contextlib.redirect_stdout(output),
        ):
            summary = self.crawl_docs.crawl_all_docs(directory.name)
        self.assertEqual(summary["failed_count"], 0, output.getvalue())
        targets = {}
        for path, html in zip(pages, converted):
            body = support._simple_soup(html)
            targets[path] = [tag.get("href") for tag in body.find_all("a")]
            targets[path] += [tag.get("src") for tag in body.find_all("img")]
        return targets, Path(directory.name)

    def test_video_links_and_posters_follow_the_served_page(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify and beautifulsoup4")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for source, clip in (
            (
                (
                    '<video src="a (1).mp4" poster="start.png">'
                    '<source src="ignored.mp4">Demo</video>'
                ),
                "a%20(1).mp4",
            ),
            ('<video poster="start.png"><source src="b.mp4">Demo</video>', "b.mp4"),
        ):
            with self.subTest(source=source):
                page = self.crawl_docs.extract_markdown(
                    '<base href="../media/"><div class="markdown-body"><p>Steps</p>'
                    + source + "</div>",
                    "/original",
                    final_url="https://example.org/docs/v1/start",
                )
                rendered = MarkdownIt().render(page["content"])
                self.assertIn(f'href="https://example.org/docs/media/{clip}"', rendered)
                self.assertIn(
                    'src="https://example.org/docs/media/start.png"', rendered
                )

    def test_labeled_video_without_fallback_has_a_readable_link(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        for clip in (
            '<video aria-label=" Watch  ] &amp; learn " src="v.mp4"></video>',
            '<video aria-label="Watch ] &amp; learn"><source src="v.mp4"></video>',
        ):
            with self.subTest(clip=clip):
                page = f'<div class="markdown-body">{clip}</div>'
                result = self.crawl_docs.extract_markdown(page, "/demo/start")
                self.assertIsNotNone(result)
                view = BeautifulSoup(
                    MarkdownIt().render(result["content"]), "html.parser"
                )
                self.assertEqual(view.a.get_text(), "Watch ] & learn")
                self.assertEqual(view.a["href"], SITE + "/demo/v.mp4")

    def test_video_label_respects_existing_content_and_visibility(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        page = (
            '<div class="markdown-body"><p>See '
            '<video aria-label="Other" src="v.mp4">Manual</video>'
            '<video aria-label="Missing"></video>'
            '<span aria-hidden="true"><video aria-label="Hidden" src="h.mp4"></video></span>'
            '<video aria-label="Poster" src="demo.mp4" poster="p.png"></video>'
            "</p></div>"
        )
        content = self.crawl_docs.extract_markdown(page, "/demo/start")["content"]
        self.assertIn(f"[Manual]({SITE}/demo/v.mp4)", content)
        self.assertIn(f"[![]({SITE}/demo/p.png)]({SITE}/demo/demo.mp4)", content)
        for name in ("Other", "Missing", "Hidden", "Poster"):
            self.assertNotIn(name, content)

    def test_video_only_article_with_a_poster_keeps_the_link(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        video = '<video poster="p.png"><source src="v.mp4"></video>'
        page = f'<div class="markdown-body">{video}</div>'
        result = self.crawl_docs.extract_markdown(page, "/demo/start")
        self.assertIsNotNone(result)
        self.assertIn(f"[![]({SITE}/demo/p.png)]({SITE}/demo/v.mp4)", result["content"])

    def test_video_links_survive_inline_conversion(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        video = '<video poster="p.png"><source src="v.mp4">Play</video>'
        for wrapper, selector in (
            ("<h2>Demo {}</h2>", "h2"),
            ("<table><tr><th>{}</th></tr></table>", "th"),
            ("<table><tr><th>Demo</th></tr><tr><td>{}</td></tr></table>", "td"),
        ):
            with self.subTest(selector=selector):
                body = wrapper.format(video)
                page = f'<div class="markdown-body">{body}</div>'
                content = self.crawl_docs.extract_markdown(page, "/demo/start")["content"]
                html = MarkdownIt().enable("table").render(content)
                node = BeautifulSoup(html, "html.parser").select_one(selector)
                self.assertIsNotNone(node.a)
                self.assertEqual(node.a["href"], SITE + "/demo/v.mp4")
                self.assertEqual(node.a.img["src"], SITE + "/demo/p.png")

    def test_direct_page_keeps_its_own_url_as_base(self) -> None:
        targets, _ = self._crawl({"/zh/docs/start": (SITE + "/zh/docs/start", BODY)})
        self.assertEqual(targets["/zh/docs/start"], _targets(SITE + "/zh/docs/start"))

    def test_redirected_page_uses_the_final_url(self) -> None:
        targets, cache = self._crawl(
            {
                "/old/start": (SITE + "/v2/docs/start", BODY),
                "/old/query": (SITE + "/v2/docs/start?lang=zh", BODY),
                "/old/host": ("https://docs.example.com/v3/start", BODY),
                # The base of one page must not leak into the next one.
                "/zh/docs/start": (SITE + "/zh/docs/start", BODY),
            }
        )
        self.assertEqual(targets["/old/start"], _targets(SITE + "/v2/docs/start"))
        self.assertEqual(targets["/old/query"], _targets(SITE + "/v2/docs/start", "?lang=zh"))
        self.assertEqual(targets["/old/host"], _targets("https://docs.example.com/v3/start"))
        self.assertEqual(targets["/zh/docs/start"], _targets(SITE + "/zh/docs/start"))
        # The page is still identified by the address it is configured under.
        self.assertIn(
            f"> **原文链接**: {SITE}/old/start\n",
            (cache / "old-start.md").read_text(encoding="utf-8"),
        )

    def test_relative_targets_preserve_empty_path_segments(self) -> None:
        html = (
            '<div class="markdown-body">'
            '<a href="assets//tenant/file?x=//y#part">file</a>'
            '<a href="../next?">next</a>'
            '<a href="//cdn.example.org/x//y">external</a>'
            '<img src="./images//logo.svg" alt="logo"></div>'
        )
        targets, _ = self._crawl({"/old": (SITE + "/v2//docs/start?lang=en", html)})
        self.assertEqual(
            targets["/old"],
            [
                SITE + "/v2//docs/assets//tenant/file?x=//y#part",
                SITE + "/v2//next?",
                "https://cdn.example.org/x//y",
                SITE + "/v2//docs/images//logo.svg",
            ],
        )

    def test_explicit_empty_fragment_targets_the_top_of_the_page(self) -> None:
        page = SITE + "/docs/start"
        html = (
            '<div class="markdown-body"><a href="#">top</a>'
            '<a href="next#">next</a><a href="?#">reset</a>'
            '<a href="#part#">section</a><a href="next">plain</a></div>'
        )
        targets, _ = self._crawl({"/old": (page + "?lang=en#previous", html)})
        self.assertEqual(
            targets["/old"],
            [
                page + "?lang=en#",
                SITE + "/docs/next#",
                page + "?#",
                page + "?lang=en#part#",
                SITE + "/docs/next",
            ],
        )

    def test_explicit_empty_query_clears_redirect_filter(self) -> None:
        page = SITE + "/v2/docs/start"
        html = (
            '<div class="markdown-body">'
            '<a href="?">reset</a><a href="?#part">part</a>'
            '<a href="next?">next</a><a href="#why?">fragment</a>'
            '<a href="?q=?">search</a><img src="?#icon" alt="logo"></div>'
        )
        targets, _ = self._crawl({"/old": (page + "?lang=zh#previous", html)})
        self.assertEqual(
            targets["/old"],
            [
                page + "?",
                page + "?#part",
                SITE + "/v2/docs/next?",
                page + "?lang=zh#why?",
                page + "?q=?",
                page + "?#icon",
            ],
        )

    def test_fragment_inherits_an_explicit_empty_query(self) -> None:
        page = SITE + "/v2/docs/start"
        body = (
            '<div class="markdown-body"><a href="#part">section</a>'
            '<a href="?q=1">search</a><img src="icon.svg" alt="logo"></div>'
        )
        for final, base in (
            (page + "?#old", ""),
            (page + "?lang=zh", '<base href="?">'),
            (page + "?lang=zh", '<base href="start?#old">'),
        ):
            with self.subTest(final=final, base=base):
                targets, _ = self._crawl({"/old": (final, base + body)})
                self.assertEqual(
                    targets["/old"],
                    [page + "?#part", page + "?q=1", SITE + "/v2/docs/icon.svg"],
                )

    def test_base_href_is_resolved_against_the_final_url(self) -> None:
        final = SITE + "/v2/docs/start"
        for tag, expected in (
            ('<base href="../shared/">', SITE + "/v2/shared/"),
            ('<base href=" /abs/page.html ">', SITE + "/abs/page.html"),
            ('<base href="//cdn.example.com/d/">', "https://cdn.example.com/d/"),
            # Only the first base with an href counts.
            ('<base target="_blank"><base href="one/"><base href="two/">', SITE + "/v2/docs/one/"),
        ):
            with self.subTest(tag=tag):
                html = f"<html><head>{tag}</head><body>{BODY}</body></html>"
                targets, _ = self._crawl({"/old/start": (final, html)})
                up = {SITE + "/abs/page.html": SITE + "/up?q=1&r=2#s"}.get(expected)
                self.assertEqual(targets["/old/start"], _targets(expected, up=up))

    def test_unusable_base_falls_back_to_the_final_url(self) -> None:
        final = SITE + "/v2/docs/start"
        for tag in (
            "<base>",
            '<base href="">',
            '<base href="http://[bad/">',
            '<base href="data:text/plain,x">',
            '<base href="javascript:void(0)">',
        ):
            with self.subTest(tag=tag):
                html = f"<html><head>{tag}</head><body>{BODY}</body></html>"
                targets, _ = self._crawl({"/old/start": (final, html)})
                self.assertEqual(targets["/old/start"], _targets(final))

    def test_angle_brackets_are_encoded_inside_angle_wrapped_destinations(self) -> None:
        final = SITE + "/v2/docs/start"
        html = (
            '<div class="markdown-body">'
            '<a href="a(b)&gt;c.html">1</a>'
            '<img src="x(1)&lt;y&gt;.png" alt="i">'
            "</div>"
        )
        targets, _ = self._crawl({"/old/start": (final, html)})
        self.assertEqual(
            targets["/old/start"],
            [
                f"<{SITE}/v2/docs/a(b)%3Ec.html>",
                f"<{SITE}/v2/docs/x(1)%3Cy%3E.png>",
            ],
        )


if __name__ == "__main__":
    unittest.main()
