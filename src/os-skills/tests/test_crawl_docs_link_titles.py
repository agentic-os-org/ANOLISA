"""Guide link and image titles must produce valid Markdown with real markdownify."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest

sys.dont_write_bytecode = True

import test_crawl_docs as support


class CrawlDocsLinkTitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()
        if not hasattr(cls.crawl_docs.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("requires real markdownify")

    def _markdown(self, body: str) -> str:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            data = self.crawl_docs.extract_markdown(
                f'<div class="markdown-body">{body}</div>', "/doc"
            )
        self.assertIsNotNone(data, output.getvalue())
        self.assertIsInstance(data["content"], str)
        return data["content"]

    def test_named_icon_can_be_the_only_link_in_the_article(self) -> None:
        content = self._markdown(
            '<a href="/package" aria-label=" Download package "><svg></svg></a>'
        )
        self.assertEqual(content, "[Download package](https://help.aliyun.com/package)")

    def test_icon_names_are_literal_and_do_not_replace_visible_content(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        content = self._markdown(
            '<p><a href="get" aria-label="Get ] &amp; &lt;file&gt;"><span></span></a> '
            '<a href="/text" aria-label="Other">Manual</a> '
            '<a href="/image" aria-label="Logo"><img src="/logo.png"></a> '
            '<a href="/blank" aria-label="  "></a></p>'
        )
        view = BeautifulSoup(MarkdownIt().render(content), "html.parser")
        links = view.find_all("a")
        self.assertEqual(len(links), 3)
        self.assertEqual(links[0].get_text(), "Get ] & <file>")
        self.assertEqual(links[0]["href"], "https://help.aliyun.com/get")
        self.assertEqual(links[1].get_text(), "Manual")
        self.assertEqual(links[2].img["src"], "https://help.aliyun.com/logo.png")
        self.assertEqual(links[2].get_text(), "")

    def test_hidden_and_linkless_icons_do_not_gain_text(self) -> None:
        content = self._markdown(
            '<p>Manual <a aria-label="No destination"><i></i></a>'
            '<a href="/x" aria-label="Hidden" aria-hidden="true"></a>'
            '<span aria-hidden="true"><a href="/y" aria-label="Hidden"></a></span></p>'
        )
        self.assertEqual(content, "Manual")

    def test_exclamation_before_link_does_not_make_an_image(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        link = '<a href="/detail">Read this</a>'
        for body in (
            f"Important!{link}",
            f"<span>Important!</span>{link}",
            f"Important!<!-- -->{link}",
            f"Important!<span>{link}</span>",
        ):
            with self.subTest(body=body):
                content = self._markdown(f"<p>{body}</p>")
                rendered = MarkdownIt().render(content)
                self.assertIn(
                    'Important!<a href="https://help.aliyun.com/detail">Read this</a>',
                    rendered,
                )
                self.assertNotIn("<img", rendered)

    def test_backslashes_before_links_and_inside_labels(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        for slashes in ("\\", "\\\\"):
            for inside in (False, True):
                with self.subTest(slashes=slashes, inside=inside):
                    warning = f"Important{slashes}!"
                    first = f'<a href="/a">{warning}</a> ' if inside else warning
                    content = self._markdown(f'<p>{first}<a href="/b">Other</a></p>')
                    view = BeautifulSoup(MarkdownIt().render(content), "html.parser")
                    expected = warning + (" " if inside else "") + "Other"
                    self.assertEqual(view.p.get_text(), expected)
                    self.assertEqual(view.p.find_all("a")[-1].get_text(), "Other")
                    self.assertIsNone(view.find("img"))

    def test_brackets_in_video_labels_keep_the_target_and_poster(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        for label in ("Step [ optional", "Step ] complete", r"Open \[ here"):
            for poster in (False, True):
                with self.subTest(label=label, poster=poster):
                    attrs = ' poster="/cover.png"' if poster else ""
                    body = (
                        f'<p><video{attrs}><source src="/v.mp4">'
                        f"<span>{label}</span></video></p>"
                    )
                    view = BeautifulSoup(
                        MarkdownIt().render(self._markdown(body)), "html.parser"
                    )
                    self.assertIsNotNone(view.a)
                    self.assertEqual(view.a["href"], "https://help.aliyun.com/v.mp4")
                    if poster:
                        self.assertEqual(
                            view.a.img["src"], "https://help.aliyun.com/cover.png"
                        )
                        self.assertEqual(view.a.img["alt"], label)
                    else:
                        self.assertEqual(view.a.get_text(), label)

    def test_addresses_inside_labels_do_not_create_nested_links(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        for address in ("https://example.org/start", "docs@example.org"):
            for tag, attr in (("a", "href"), ("video", "src")):
                with self.subTest(address=address, tag=tag):
                    body = f'<p><{tag} {attr}="/more">&lt;{address}&gt;</{tag}></p>'
                    view = BeautifulSoup(
                        MarkdownIt().render(self._markdown(body)), "html.parser"
                    )
                    self.assertEqual(
                        [a["href"] for a in view.find_all("a")],
                        ["https://help.aliyun.com/more"],
                    )
                    self.assertEqual(view.a.get_text(), f"<{address}>")

    def test_label_escaping_leaves_code_and_standalone_autolinks_alone(self) -> None:
        body = (
            '<p><video src="/v.mp4"><code>arr[0]</code></video></p>'
            "<p>&lt;https://example.org/docs&gt;</p>"
        )
        content = self._markdown(body)
        self.assertIn("[`arr[0]`](https://help.aliyun.com/v.mp4)", content)
        self.assertIn("<https://example.org/docs>", content)

    def test_exclamation_before_video_links(self) -> None:
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        for video in (
            '<video src="/v.mp4" poster="/p.png">video</video>',
            '<video src="/v.mp4">video</video>',
            '<video><source src="/v.mp4">video</video>',
        ):
            for wrapper in ("{}", "<span>{}</span>", "<span><span>{}</span></span>"):
                with self.subTest(video=video, wrapper=wrapper):
                    body = f"<p>Important!{wrapper.format(video)}</p>"
                    content = self._markdown(body)
                    view = BeautifulSoup(MarkdownIt().render(content), "html.parser")
                    self.assertEqual(view.p.contents[0], "Important!")
                    self.assertEqual(view.a["href"], "https://help.aliyun.com/v.mp4")
                    self.assertEqual(len(view.find_all("img")), int("poster" in video))

    def test_real_image_and_code_keep_their_exclamations(self) -> None:
        content = self._markdown(
            '<p><code>Stop!</code><a href="/next">Next</a></p>'
            '<p><a href="/open"><img alt="Hi!" src="/photo.png"></a></p>'
        )
        self.assertIn("`Stop!`[Next]", content)
        self.assertIn("[![Hi!](https://help.aliyun.com/photo.png)]", content)
        picture = self._markdown(
            '<p>Look!<picture><img src="/p.png" alt="pic"></picture></p>'
        )
        self.assertIn("Look!![pic](https://help.aliyun.com/p.png)", picture)

    def test_quoted_link_and_image_titles_keep_original_text(self) -> None:
        markdown = self._markdown(
            '<a href="https://example.com/page" '
            'title="say &quot;hi&quot; now">link</a>'
            '<img src="https://example.com/pic.png" title="say &quot;hi&quot;">'
        )
        self.assertIn(r'[link](https://example.com/page "say \"hi\" now")', markdown)
        self.assertIn(r'![](https://example.com/pic.png "say \"hi\"")', markdown)
        self.assertNotIn("%22", markdown)

    def test_literal_character_references_survive_link_and_image_titles(self) -> None:
        for literal in ("&copy;", "&#47;", "&#x22;"):
            with self.subTest(literal=literal):
                title = "Type " + literal.replace("&", "&amp;") + " then A &amp; B"
                markdown = self._markdown(
                    f'<a href="/page" title="{title}">link</a>'
                    f'<img src="/pic" title="{title}" alt="picture">'
                )
                expected = "Type &amp;" + literal[1:] + " then A & B"
                self.assertEqual(markdown.count(f'"{expected}"'), 2, markdown)

    def test_multiline_titles_are_flattened_before_conversion(self) -> None:
        for raw_title, expected_title in (
            ("line one&#10;line two", "line one line two"),
            ("line one&#10;&#10;line two", "line one  line two"),
            ("tab&#9;separated&#13;&#10;lines", "tab separated  lines"),
        ):
            with self.subTest(title=raw_title):
                markdown = self._markdown(
                    f'<a href="https://example.com/page" '
                    f'title="{raw_title}">link</a>'
                )
                self.assertIn(
                    f'[link](https://example.com/page "{expected_title}")',
                    markdown,
                )
                self.assertNotIn("line one\n", markdown)
                self.assertNotIn("&#", markdown)

    def test_backslashes_in_link_and_image_titles_are_escaped(self) -> None:
        for raw_title, expected_title in (
            ("C:\\", r"C:\\"),
            ("C:\\\\", r"C:\\\\"),
            ("C:\\\\\\", r"C:\\\\\\"),
            (r"a\*b", r"a\\*b"),
            (r"a\&quot;b", r"a\\\"b"),
            (r"a\\&quot;b", r"a\\\\\"b"),
            ("line one&#10;line two\\", r"line one line two\\"),
        ):
            with self.subTest(title=raw_title):
                markdown = self._markdown(
                    f'<a href="https://example.com/page" '
                    f'title="{raw_title}">link</a>'
                    f'<img src="https://example.com/pic.png" '
                    f'title="{raw_title}">'
                )
                self.assertIn(
                    f'[link](https://example.com/page "{expected_title}")',
                    markdown,
                )
                self.assertIn(
                    f'![](https://example.com/pic.png "{expected_title}")',
                    markdown,
                )

    def test_titles_are_sanitized_even_for_blank_or_malformed_targets(self) -> None:
        cases = (
            (
                '<a href=" " title="line one&#10;line two\\">link</a>',
                r'[link](  "line one line two\\")',
            ),
            (
                '<a href="http://[::1" title="line one&#13;&#10;line two\\">link</a>',
                r'[link](http://[::1 "line one  line two\\")',
            ),
            (
                '<img src="" alt="pic" title="line one&#10;line two\\">',
                r'![pic]( "line one line two\\")',
            ),
            (
                '<img src="http://[::1" alt="pic" title="line one&#10;line two\\">',
                r'![pic](http://[::1 "line one line two\\")',
            ),
        )
        for html, expected in cases:
            with self.subTest(html=html):
                markdown = self._markdown(f"<p>body {html}</p>")
                self.assertIn(expected, markdown)
                self.assertNotIn("line one\n", markdown)


if __name__ == "__main__":
    unittest.main()
