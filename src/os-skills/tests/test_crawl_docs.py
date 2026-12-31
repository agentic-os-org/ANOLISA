"""Regression tests for HTTP error and empty-content handling in crawl_docs.py.

`crawl_docs.py` refreshes the local Markdown cache used by `anolisa-guide`
(`check_docs.py` runs it and inspects its exit status). Uses only the
Python standard library so `.github/workflows/os-skills-prebuilt-ci.yaml`
can execute it without external packages.
"""

from __future__ import annotations

import contextlib
import html.parser
import importlib.util
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# Avoid writing .pyc files into tracked skill directories (keeps raw packaging tests clean).
sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
)


class _FakeHTTPError(Exception):
    def __init__(self, message: str = "", response=None) -> None:
        super().__init__(message)
        self.response = response


class _FakeResponse:
    """Minimal requests.Response stand-in matching raise_for_status()."""

    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        reason: str = "OK",
        url: str = "https://help.aliyun.com/zh/alinux/faq",
        http_error_cls: type[Exception] = _FakeHTTPError,
    ) -> None:
        self.status_code, self.text, self.reason, self.url = status_code, text, reason, url
        self.encoding = "utf-8"
        self.content = text.encode(self.encoding)
        self._http_error_cls = http_error_cls

    def raise_for_status(self) -> None:
        if 400 <= self.status_code < 600:
            raise self._http_error_cls(
                f"{self.status_code} Error: {self.reason} for url: {self.url}",
                response=self,
            )


class _SimpleText(str):
    """NavigableString stand-in that can replace itself in the DOM."""

    def __new__(cls, value: str, parent: _SimpleTag):
        node = super().__new__(cls, value)
        node.parent = parent
        return node

    def replace_with(self, value: str) -> None:
        siblings = self.parent.children
        index = next(i for i, sibling in enumerate(siblings) if sibling is self)
        siblings[index] = _SimpleText(value, self.parent)


class _SimpleTag:
    """Minimal BeautifulSoup Tag stand-in backed by stdlib html.parser."""

    def __init__(self, name: str, attrs: dict[str, str], parent: _SimpleTag | None = None) -> None:
        self.name, self.attrs, self.parent = name, attrs, parent
        self.children: list[_SimpleTag | str] = []

    def get(self, key: str, default=None):
        return self.attrs.get(key, default)

    def __setitem__(self, key: str, value: str) -> None:
        self.attrs[key] = value

    def __delitem__(self, key: str) -> None:
        del self.attrs[key]

    def __copy__(self) -> _SimpleTag:
        clone = _SimpleTag(self.name, dict(self.attrs), self.parent)
        clone.children = list(self.children)
        return clone

    def append(self, child: _SimpleTag) -> None:
        child.parent = self
        self.children.append(child)

    def new_tag(self, name: str) -> _SimpleTag:
        return _SimpleTag(name, {})

    def _matches(self, name=None, attrs=None, class_=None) -> bool:
        if name is not None:
            names = name if isinstance(name, (list, tuple, set)) else (name,)
            if self.name not in names:
                return False
        if class_ is not None and class_ not in self.attrs.get("class", "").split():
            return False
        return attrs is None or all(self.attrs.get(k) == v for k, v in attrs.items())

    def find_all(self, name=None, attrs=None, class_=None) -> list[_SimpleTag]:
        found: list[_SimpleTag] = []
        for child in self.children:
            if isinstance(child, _SimpleTag):
                if child._matches(name=name, attrs=attrs, class_=class_):
                    found.append(child)
                found.extend(child.find_all(name=name, attrs=attrs, class_=class_))
        return found

    def find(self, name=None, attrs=None, class_=None) -> _SimpleTag | None:
        matches = self.find_all(name=name, attrs=attrs, class_=class_)
        return matches[0] if matches else None

    def get_text(self, strip: bool = False) -> str:
        text = "".join(c if isinstance(c, str) else c.get_text(False) for c in self.children)
        return text.strip() if strip else text

    def insert_before(self, node: _SimpleTag | str) -> None:
        assert self.parent is not None
        siblings = self.parent.children
        if isinstance(node, _SimpleTag):
            node.parent = self.parent
            siblings.insert(siblings.index(self), node)
        else:
            siblings.insert(siblings.index(self), html.escape(node))

    def replace_with(self, text: str) -> None:
        self.insert_before(text)
        self.decompose()

    def extend(self, children: list[_SimpleTag | str]) -> None:
        for child in children:
            if isinstance(child, _SimpleTag):
                if child.parent is not None:
                    child.parent.children.remove(child)
                child.parent = self
            self.children.append(child)

    def decompose(self) -> None:
        if self.parent is not None and self in self.parent.children:
            self.parent.children.remove(self)
        self.children.clear()

    @property
    def next_sibling(self) -> _SimpleTag | str | None:
        if self.parent is None:
            return None
        siblings = self.parent.children
        index = siblings.index(self) + 1
        return siblings[index] if index < len(siblings) else None

    def __str__(self) -> str:
        inner = "".join(str(c) for c in self.children)
        if self.name == "[document]":
            return inner
        attrs = "".join(f' {k}="{v}"' for k, v in self.attrs.items())
        return f"<{self.name}{attrs}>{inner}</{self.name}>"


class _SimpleSoupParser(html.parser.HTMLParser):
    VOID_TAGS = {"meta", "br", "hr", "img", "input", "link"}

    def __init__(self) -> None:
        super().__init__()
        self.root = _SimpleTag("[document]", {})
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _SimpleTag(tag, {k: (v or "") for k, v in attrs}, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag not in self.VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].name == tag:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        parent = self._stack[-1]
        parent.children.append(_SimpleText(data, parent))


def _simple_soup(markup: str, _parser: str = "html.parser") -> _SimpleTag:
    parser = _SimpleSoupParser()
    parser.feed(markup)
    return parser.root


def _simple_markdownify(html_text: str, **_kwargs) -> str:
    return _simple_soup(html_text).get_text(strip=False)


def _build_stub_modules() -> dict[str, types.ModuleType]:
    stubs: dict[str, types.ModuleType] = {}
    for mod_name in ("requests", "bs4", "markdownify"):
        if mod_name in sys.modules:
            continue
        try:
            __import__(mod_name)
            continue
        except ImportError:
            pass
        if mod_name == "requests":
            req, exc = types.ModuleType("requests"), types.ModuleType("requests.exceptions")
            exc.RequestException, exc.HTTPError = Exception, _FakeHTTPError
            req.exceptions, req.RequestException, req.HTTPError, req.get = exc, Exception, _FakeHTTPError, None
            stubs["requests"], stubs["requests.exceptions"] = req, exc
        elif mod_name == "bs4":
            bs4_mod = types.ModuleType("bs4")
            bs4_mod.BeautifulSoup = _simple_soup
            stubs["bs4"] = bs4_mod
        else:
            md_mod = types.ModuleType("markdownify")
            md_mod.markdownify = _simple_markdownify
            stubs["markdownify"] = md_mod
    return stubs


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _build_stub_modules()):
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


VALID_DOC_HTML = (
    '<!DOCTYPE html><html><head><title>FAQ - Alibaba Cloud Linux</title>'
    '<meta name="last-modified" content="2026-05-28T14:44:30+08:00" /></head>'
    '<body><h1>FAQ</h1><div class="markdown-body"><script>x()</script>'
    '<h2>What is ANOLISA?</h2><p>ANOLISA is an Agentic OS.</p></div></body></html>'
)
ERROR_502_HTML = "<html><head><title>502 Bad Gateway</title></head><body><h1>502 Bad Gateway</h1></body></html>"
ERROR_404_HTML = "<html><head><title>404 Not Found</title></head><body><h1>404 Not Found</h1></body></html>"
EMPTY_CONTAINER_HTML = (
    '<html><head><title>Empty</title></head><body><h1>Empty</h1>'
    '<div class="markdown-body"><script>x=1</script><style>a{}</style><nav>n</nav></div></body></html>'
)
CACHED_VALID_MD = (
    "# FAQ\n\n> **爬取时间**: 2026-06-01 12:00:00\n"
    "> **原文链接**: https://help.aliyun.com/zh/alinux/faq\n"
    "> **文档更新**: 2026-05-28T14:44:30+08:00\n\n---\n\nExisting valid cached documentation.\n"
)


class CrawlDocsDestinationTests(unittest.TestCase):

    def test_backslashes_in_link_and_image_destinations(self):
        crawler = _load_crawl_docs()
        page = (
            '<div class="markdown-body">'
            '<a href="part\\">Read</a>'
            '<img src="/map(1)\\).png?from=%5C" alt="Map"></div>'
        )
        with mock.patch.object(crawler, "_convert_guide", return_value="ok") as convert:
            crawler.extract_markdown(page, "/docs/index.html")
        body = _simple_soup(convert.call_args.args[0])
        self.assertEqual(body.find("a").get("href"), crawler.BASE_URL + "/docs/part%5C")
        self.assertEqual(
            body.find("img").get("src"), f"<{crawler.BASE_URL}/map(1)%5C).png?from=%5C>"
        )

    def test_literal_backslashes_in_prose_survive_rendering(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from bs4 import BeautifulSoup
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires beautifulsoup4 and markdown-it-py")

        markdown = MarkdownIt().enable("table")
        for text in (r"Use \. or \+", r"Path C:\work\*\*.json", r"Share \\host\dir"):
            for template in ("<p>{}</p>", "<table><tr><th>{}</th></tr></table>"):
                with self.subTest(text=text, template=template):
                    page = f'<div class="markdown-body">{template.format(text)}</div>'
                    content = crawler.extract_markdown(page, "/guide")["content"]
                    view = BeautifulSoup(markdown.render(content), "html.parser")
                    self.assertEqual(view.get_text().strip(), text)
                    self.assertIsNone(view.find("em"))

    def test_literal_prose_backticks_do_not_start_code_spans(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for fragment, expected, code in (
            (
                "<p>Press ` to quote, then run <code>ls</code>.</p>",
                "Press ` to quote, then run ls.",
                ["ls"],
            ),
            ("<p>Type `foo` literally.</p>", "Type `foo` literally.", []),
            *(
                (
                    f"<p>Use {slashes}` and <code>ls</code>.</p>",
                    f"Use {slashes}` and ls.",
                    ["ls"],
                )
                for slashes in ("\\", "\\\\", "\\\\\\")
            ),
            (
                "<p>Type `foo` with `&lt;ID&gt;` as &lt;instance-id&gt;.</p>",
                "Type `foo` with <ID> as <instance-id>.",
                ["<ID>"],
            ),
            ("<h2>Use ` and <code>ls</code></h2>", "Use ` and ls", ["ls"]),
            (
                "<p>Literal ``pair`` and <code>cmd</code>.</p>",
                "Literal ``pair`` and cmd.",
                ["cmd"],
            ),
            (
                "<p>Use &#96; and <code>date</code>.</p>",
                "Use ` and date.",
                ["date"],
            ),
        ):
            with self.subTest(fragment=fragment):
                html = f'<div class="markdown-body">{fragment}</div>'
                content = crawler.extract_markdown(html, "/guide")["content"]
                rendered = _simple_soup(MarkdownIt().render(content))
                self.assertEqual(rendered.get_text().strip(), expected)
                self.assertEqual([tag.get_text() for tag in rendered.find_all("code")], code)

        html = (
            '<div class="markdown-body"><table><tr><th>Key</th></tr>'
            '<tr><td>Press ` and run <code>ls</code></td></tr></table></div>'
        )
        content = crawler.extract_markdown(html, "/guide")["content"]
        table = _simple_soup(MarkdownIt("commonmark").enable("table").render(content))
        cell = table.find("td")
        self.assertEqual(cell.get_text(), "Press ` and run ls")
        self.assertEqual(cell.find("code").get_text(), "ls")

    def test_prose_and_link_labels_keep_literal_character_references(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for extra in ("", "<code>&amp;copy;</code><pre>&amp;#65;</pre>"):
            with self.subTest(extra=extra):
                html = (
                    '<div class="markdown-body">'
                    '<p>Enter &amp;#x2F; &amp;lt;file&amp;gt; &amp;#65; and A &amp; B.</p>'
                    f'<a href="/overview">&amp;copy;</a>{extra}</div>'
                )
                content = crawler.extract_markdown(html, "/guide")["content"]
                body = _simple_soup(MarkdownIt().render(content))
                self.assertEqual(body.find("p").get_text(), "Enter &#x2F; &lt;file&gt; &#65; and A & B.")
                link = body.find("a")
                self.assertEqual(link.get_text(), "&copy;")
                self.assertEqual(link.get("href"), crawler.BASE_URL + "/overview")
                if extra:
                    self.assertEqual(body.find("code").get_text(), "&copy;")
                    self.assertEqual(body.find("pre").get_text().strip(), "&#65;")

    def test_image_description_normalization(self) -> None:
        crawler = _load_crawl_docs()
        self.assertEqual(
            crawler._normalize_image_alt("CLI\r\n  \noptions: <PATH> &copy;"),
            "CLI options: &lt;PATH&gt; &amp;copy;",
        )
        self.assertEqual(crawler._normalize_image_alt("A  B"), "A  B")

    def test_image_only_link_survives_multiline_and_literal_alt(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for raw, expected in (
            ("cli&#10;&#10;options", "cli options"),
            ("&lt;PATH&gt; &amp;copy; &amp;#65;", "<PATH> &copy; &#65;"),
            ("[ID]&#13;&#10;*name* &amp; mode", "[ID] *name* & mode"),
        ):
            with self.subTest(raw=raw):
                html = (
                    '<div class="markdown-body"><a href="/manual">'
                    f'<img src="/map.png" alt="{raw}"></a></div>'
                )
                content = crawler.extract_markdown(html, "/guide")["content"]
                body = _simple_soup(MarkdownIt().render(content))
                link = body.find("a")
                self.assertIsNotNone(link, content)
                self.assertEqual(link.get("href"), crawler.BASE_URL + "/manual")
                image = link.find("img")
                self.assertIsNotNone(image, content)
                self.assertEqual(image.get("src"), crawler.BASE_URL + "/map.png")
                self.assertEqual(image.get("alt"), expected)

    def test_inline_image_descriptions_remain_literal(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for label in ("a`b`c", "*note* and _x_", "Use ` then **bold**"):
            image = f'<img src="/a.png" alt="{label}">'
            for fragment, target in (
                (f"<h2>{image}</h2>", "h2"),
                (f"<table><tr><th>Icon</th></tr><tr><td>{image}</td></tr></table>", "td"),
                (f'<h3><a href="/manual">{image}</a> <code>ls</code></h3>', "h3"),
                (f"<p>See {image} <code>ls</code></p>", "p"),
                (f"<figure>{image}</figure>", "p"),
                (f"<div>{image}</div>", "p"),
                (f"<blockquote>{image}</blockquote>", "blockquote"),
            ):
                with self.subTest(label=label, target=target):
                    html = f'<div class="markdown-body">{fragment}</div>'
                    content = crawler.extract_markdown(html, "/guide")["content"]
                    rendered = _simple_soup(MarkdownIt("commonmark").enable("table").render(content))
                    section = rendered.find(target)
                    img = section.find("img")
                    if img is None:
                        self.assertEqual(section.get_text(), label)
                    else:
                        self.assertEqual(img.get("alt"), label)
                        self.assertEqual(img.get("src"), crawler.BASE_URL + "/a.png")
                    if target == "h3":
                        self.assertEqual(section.find("a").get("href"), crawler.BASE_URL + "/manual")
                    expected_code = ["ls"] if "<code>" in fragment else []
                    self.assertEqual([node.get_text() for node in section.find_all("code")], expected_code)
                    self.assertFalse(section.find_all(["em", "strong"]))

    def test_link_keeps_literal_entity_in_query(self):
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        page = (
            '<div class="markdown-body">'
            '<a href="/api?x=1&amp;copy;y=2&amp;v=3">doc</a></div>'
        )
        self.assertEqual(
            crawler.extract_markdown(page, "/guide")["content"],
            "[doc](https://help.aliyun.com/api?x=1&amp;copy;y=2&v=3)",
        )

    def test_image_keeps_literal_numeric_reference_in_path(self):
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        page = (
            '<div class="markdown-body">'
            '<img alt="map" src="/v(2)/map&amp;#65;.svg"></div>'
        )
        self.assertEqual(
            crawler.extract_markdown(page, "/guide")["content"],
            "![map](<https://help.aliyun.com/v(2)/map&amp;#65;.svg>)",
        )

    def test_disclosure_labels_do_not_run_into_commands(self):
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        page = (
            '<div class="markdown-body">Choose a system'
            '<details><summary>For Debian</summary>apt install foo</details>'
            '<details open><summary>For <strong>Fedora</strong></summary>'
            'dnf install foo</details>Done</div>'
        )
        content = crawler.extract_markdown(page, "/guide")["content"]
        self.assertEqual(
            content.split("\n\n"),
            ["Choose a system", "For Debian", "apt install foo",
             "For **Fedora**", "dnf install foo", "Done"],
        )

    def test_literal_brackets_in_link_text_and_image_alt(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for label in (
            "Ctrl+]",
            "Press [ to go back",
            r"Literal \]",
            "[[keys]]",
            "see [foo ](/x/[a) docs",
            "[foo ](/x/[a)",
            r"show \`cmd\`",
        ):
            with self.subTest(label=label):
                html = (
                    '<div class="markdown-body">'
                    f'<a href="/jump"><strong>{label}</strong> <code>]</code></a>'
                    f'<a href="/manual"><img src="/keys.png" alt="{label}"></a>'
                    "</div>"
                )
                content = crawler.extract_markdown(html, "/guide")["content"]
                body = _simple_soup(MarkdownIt().render(content))
                links = body.find_all("a")
                self.assertEqual(
                    [a.get("href") for a in links],
                    [crawler.BASE_URL + "/jump", crawler.BASE_URL + "/manual"],
                )
                self.assertEqual(links[0].find("strong").get_text(), label)
                self.assertEqual(links[0].find("code").get_text(), "]")
                image = links[1].find("img")
                self.assertEqual(image.get("src"), crawler.BASE_URL + "/keys.png")
                self.assertEqual(image.get("alt"), label)

    def test_link_code_spans_and_literal_image_alt(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for ticks, code in (("`", r"log [1] cmd\path"), ("``", r"a_b ` Ctrl+] \x")):
            with self.subTest(code=code):
                label = f"key ] then {ticks}{code}{ticks}"
                fragment = (
                    f'<a href="/jump">{label}</a>'
                    f'<img src="/keys.png" alt="{label}">'
                )
                body = _simple_soup(
                    MarkdownIt().render(crawler._convert_guide(fragment))
                )
                link = body.find("a")
                self.assertEqual(link.get("href"), "/jump")
                self.assertEqual(link.find("code").get_text(), code)
                self.assertEqual(body.find("img").get("alt"), label)

    def test_heading_image_keeps_the_only_link_to_a_manual(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for heading, alt in (("h2", ""), ("h3", "Details")):
            with self.subTest(heading=heading):
                html = (
                    f'<div class="markdown-body"><{heading}>Next '
                    f'<a href="/manual"><img src="/guide.png" alt="{alt}"></a>'
                    f'</{heading}></div>'
                )
                if alt:
                    html = html.replace("</div>", "<pre>example</pre></div>")
                content = crawler.extract_markdown(html, "/guide")["content"]
                section = _simple_soup(MarkdownIt().render(content)).find(heading)
                link = section.find("a")
                self.assertIsNotNone(link)
                self.assertEqual(link.get("href"), crawler.BASE_URL + "/manual")
                self.assertEqual(link.find("img").get("src"), crawler.BASE_URL + "/guide.png")
                self.assertEqual(link.find("img").get("alt"), alt)

    def test_heading_keeps_direct_and_wrapped_diagrams(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        for alt, wrapped, extra in (("", False, ""), ("Layout", True, "<pre>demo</pre>")):
            with self.subTest(alt=alt, wrapped=wrapped):
                diagram = f'<img src="/diagram.svg" alt="{alt}">'
                if wrapped:
                    diagram = f'<a href="/manual"><span>{diagram}</span></a>'
                html = f'<div class="markdown-body"><h2>{diagram}</h2>{extra}</div>'
                content = crawler.extract_markdown(html, "/guide")["content"]
                heading = _simple_soup(MarkdownIt().render(content)).find("h2")
                if wrapped:
                    heading = heading.find("a")
                    self.assertIsNotNone(heading)
                    self.assertEqual(heading.get("href"), crawler.BASE_URL + "/manual")
                image = heading.find("img")
                self.assertIsNotNone(image)
                self.assertEqual(image.get("src"), crawler.BASE_URL + "/diagram.svg")
                self.assertEqual(image.get("alt"), alt)

    def test_checklist_dom_without_optional_packages(self) -> None:
        crawler = _load_crawl_docs()
        body = _simple_soup(
            '<ul><li><p><input type="checkbox" checked>Install</p></li>'
            '<li><label><input type="CHECKBOX">Restart</label></li>'
            '<li>Extra <input type="checkbox"></li>'
            '<li><input type="checkbox">A <input type="checkbox" checked>B</li></ul>'
        )
        crawler._mark_task_items(body)
        items = body.find_all("li")
        self.assertEqual(items[0].get_text(), "[x] Install")
        self.assertEqual(items[1].get_text(), "[ ] Restart")
        self.assertEqual(len(items[2].find_all("input")), 1)
        self.assertEqual(len(items[3].find_all("input")), 2)

    def test_nested_checklist_keeps_each_items_own_control(self) -> None:
        crawler = _load_crawl_docs()
        body = _simple_soup(
            '<ul><li><input type="checkbox" checked> Parent'
            '<ul><li><p><input type="checkbox"> Child</p></li></ul></li></ul>'
        )
        crawler._mark_task_items(body)
        parent, child = body.find_all("li")
        self.assertEqual(parent.children[0], "[x] ")
        self.assertEqual(child.find("p").get_text(), "[ ] Child")
        self.assertEqual(body.find_all("input"), [])

    def test_checklist_only_joins_leading_breaks_in_the_label(self) -> None:
        crawler = _load_crawl_docs()
        body = _simple_soup(
            '<ul><li><p><input type="checkbox" checked> <br>  Run<br>then wait</p></li>'
            '<li><p><input type="checkbox"></p><p>Separate paragraph</p></li></ul>'
        )
        crawler._mark_task_items(body)
        joined, separate = body.find_all("li")
        self.assertEqual(joined.find("p").get_text(), "[x] Runthen wait")
        self.assertEqual(len(joined.find_all("br")), 1)
        self.assertIsNotNone(separate.find("input"))
        self.assertEqual(separate.get_text(), "Separate paragraph")

    def test_table_images_keep_their_sources_and_links(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")

        table = (
            '<table><tr><th><img src="status.png" alt="Status"></th></tr>'
            '<tr><td><p><a href="manual"><span>'
            '<img src="/fig 1.png" alt="" title="CLI | options">'
            "</span></a></p></td></tr></table>"
        )
        for example in ("", "<pre>example</pre>"):
            with self.subTest(example=example):
                html = f'<div class="markdown-body">{table}{example}</div>'
                content = crawler.extract_markdown(html, "/docs/index")["content"]
                self.assertIn(
                    "![Status](https://help.aliyun.com/docs/status.png)", content
                )
                self.assertIn(
                    r'[![](https://help.aliyun.com/fig%201.png "CLI \| options")]'
                    "(https://help.aliyun.com/docs/manual)",
                    content,
                )

    def test_parentheses_in_link_and_image_targets(self) -> None:
        crawler = _load_crawl_docs()
        html = (
            '<div class="markdown-body">'
            '<a href="part).html?q=a%20b#notes">Read</a>'
            '<img src="/fig( 1.png" alt="Figure"></div>'
        )
        with mock.patch.object(
            crawler.markdownify, "markdownify", return_value="ok"
        ) as md:
            crawler.extract_markdown(html, "/docs/index.html")
        body = _simple_soup(md.call_args.args[0])
        self.assertEqual(
            body.find("a").get("href"),
            f"<{crawler.BASE_URL}/docs/part).html?q=a%20b#notes>",
        )
        self.assertEqual(
            body.find("img").get("src"), f"<{crawler.BASE_URL}/fig(%201.png>"
        )

    def test_rendered_targets_keep_unpaired_parentheses(self) -> None:
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        html = (
            '<div class="markdown-body">'
            '<a href="?q=)#notes" title="More">Read</a>'
            '<img src="fig(1.png" alt="Figure"></div>'
        )
        content = crawler.extract_markdown(html, "/docs/index.html")["content"]
        body = _simple_soup(MarkdownIt().render(content))
        self.assertEqual(
            body.find("a").get("href"), crawler.BASE_URL + "/docs/index.html?q=)#notes"
        )
        self.assertEqual(body.find("a").get("title"), "More")
        self.assertEqual(
            body.find("img").get("src"), crawler.BASE_URL + "/docs/fig(1.png"
        )

    def test_spaces_in_link_and_image_targets(self) -> None:
        crawler = _load_crawl_docs()
        html = (
            '<div class="markdown-body">'
            '<a href="a b%20c.html?q=one two#part">Read more</a>'
            '<img src="/图 1.png" alt="First diagram"></div>'
        )
        with mock.patch.object(crawler.markdownify, "markdownify", return_value="ok") as md:
            crawler.extract_markdown(html, "/docs/index.html")
        body = _simple_soup(md.call_args.args[0])
        self.assertEqual(
            body.find("a").get("href"),
            crawler.BASE_URL + "/docs/a%20b%20c.html?q=one%20two#part",
        )
        self.assertEqual(body.find("a").get_text(), "Read more")
        self.assertEqual(body.find("img").get("src"), crawler.BASE_URL + "/图%201.png")
        self.assertEqual(body.find("img").get("alt"), "First diagram")


class CrawlDocsHttpErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()
        cls.http_error_cls = getattr(cls.crawl_docs.requests, "HTTPError", _FakeHTTPError)

    def _response(self, status_code: int, text: str, reason: str = "Error") -> _FakeResponse:
        return _FakeResponse(status_code, text, reason, http_error_cls=self.http_error_cls)

    def _crawl(self, ref_dir: Path, doc_urls: list[tuple[str, str]], responses: dict[str, _FakeResponse]):
        with (
            mock.patch.object(self.crawl_docs, "DOC_URLS", doc_urls),
            mock.patch.object(self.crawl_docs.requests, "get", side_effect=lambda url, **_kw: responses[url]),
            mock.patch.object(self.crawl_docs.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return self.crawl_docs.crawl_all_docs(ref_dir)

    def _run_main(self, ref_dir: Path, doc_urls: list[tuple[str, str]], responses: dict[str, _FakeResponse]):
        stderr = io.StringIO()
        with (
            mock.patch.object(self.crawl_docs, "DOC_URLS", doc_urls),
            mock.patch.object(self.crawl_docs.requests, "get", side_effect=lambda url, **_kw: responses[url]),
            mock.patch.object(self.crawl_docs.time, "sleep"),
            mock.patch.object(sys, "argv", ["crawl_docs.py", "--output-dir", str(ref_dir)]),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            rc = self.crawl_docs.main()
        return rc, stderr.getvalue()

    def test_get_page_content_rejects_http_errors(self) -> None:
        for code, body, reason in (
            (404, ERROR_404_HTML, "Not Found"),
            (500, "<html><body>Internal Server Error</body></html>", "Internal Server Error"),
            (502, ERROR_502_HTML, "Bad Gateway"),
            (503, "<html><body>Service Unavailable</body></html>", "Service Unavailable"),
        ):
            with self.subTest(status_code=code):
                resp = self._response(code, body, reason)
                with (
                    mock.patch.object(self.crawl_docs.requests, "get", return_value=resp),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertIsNone(self.crawl_docs.get_page_content("/zh/alinux/faq"))

    def test_get_page_content_rejects_empty_2xx_body(self) -> None:
        for code, body in ((200, ""), (200, "   \n\t  "), (204, "")):
            with self.subTest(status_code=code, body=repr(body)):
                resp = self._response(code, body, "OK")
                with (
                    mock.patch.object(self.crawl_docs.requests, "get", return_value=resp),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertIsNone(self.crawl_docs.get_page_content("/zh/alinux/faq"))

    def test_get_page_content_returns_html_on_200(self) -> None:
        resp = self._response(200, VALID_DOC_HTML, "OK")
        with mock.patch.object(self.crawl_docs.requests, "get", return_value=resp):
            self.assertEqual(self.crawl_docs.get_page_content("/zh/alinux/faq"), VALID_DOC_HTML)

    def test_extract_markdown_fails_closed_on_missing_or_empty_content(self) -> None:
        for label, html_doc in (
            ("missing_container", ERROR_502_HTML),
            ("stripped_only_container", EMPTY_CONTAINER_HTML),
            ("blank_html", "   "),
        ):
            with self.subTest(case=label), contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(self.crawl_docs.extract_markdown(html_doc, "/zh/alinux/faq"))

    def test_guide_language_uses_the_first_valid_class_on_code_then_pre(self) -> None:
        pre = mock.Mock()
        pre.find_parent.return_value = None
        pre.get.return_value = ["pre", "codeblock", "language-bash"]
        code = pre.find.return_value
        code.get.return_value = ["language-", "language-bad`", "language-c++"]
        self.assertEqual(self.crawl_docs._fence_language(pre), "c++")
        code.get.return_value = ["highlight"]
        self.assertEqual(self.crawl_docs._fence_language(pre), "bash")
        pre.find.return_value = None
        self.assertEqual(self.crawl_docs._fence_language(pre), "bash")
        pre.get.return_value = ["language-foo\nbar", "language-html>"]
        self.assertEqual(self.crawl_docs._fence_language(pre), "")

    def test_cached_examples_keep_their_own_fence_languages(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        html = (
            '<div class="markdown-body">'
            '<pre class="pre codeblock language-bash"><code>ws-ckpt --version</code></pre>'
            '<pre class="language-text"><code class="language-json">{}</code></pre>'
            '<pre class="language-md"><code>```\n  snippet\n```</code></pre>'
            '<pre>plain</pre></div>'
        )
        content = self.crawl_docs.extract_markdown(html, "/guide")["content"]
        self.assertEqual(
            content.strip(),
            "```bash\nws-ckpt --version\n```\n\n```json\n{}\n```\n\n"
            "````md\n```\n  snippet\n```\n````\n\n```\nplain\n```",
        )

    def test_table_pre_language_is_not_part_of_the_inline_example(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        html = (
            '<div class="markdown-body"><table><tr><td>'
            '<pre class="language-bash"><code>pwd</code></pre>'
            '</td></tr></table></div>'
        )
        content = self.crawl_docs.extract_markdown(html, "/guide")["content"]
        self.assertIn("| ``` pwd ``` |", content)

    def test_embedded_fences_stay_inside_their_example(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        for length in (3, 4):
            with self.subTest(length=length):
                ticks = chr(96) * length
                outer = ticks + chr(96)
                body = f"before\n{ticks}\n\n\n\n- next"
                html = (
                    '<div class="markdown-body"><pre><code class="language-md">'
                    f"{body}\n</code></pre><pre><code>plain</code></pre></div>"
                )
                content = self.crawl_docs.extract_markdown(html, "/guide")["content"]
                self.assertIn(f"{outer}md\n{body}\n{outer}\n", content)
                self.assertTrue(content.rstrip().endswith("```\nplain\n```"))

    def test_embedded_fence_preserves_blank_lines_at_code_boundaries(self) -> None:
        if not hasattr(self.crawl_docs.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        example = "before\n```\ninside\n```\nafter"
        for prefix, suffix in (("\n", "\n"), ("", "\n\n"), ("\n\n", "\n\n\n"), ("", "")):
            with self.subTest(prefix=prefix, suffix=suffix):
                body = prefix + example + suffix
                html = f'<div class="markdown-body"><pre><code class="language-md">{body}</code></pre></div>'
                content = self.crawl_docs.extract_markdown(html, "/guide")["content"]
                blocks = [token for token in MarkdownIt().parse(content) if token.type == "fence"]
                self.assertEqual(len(blocks), 1)
                self.assertEqual(blocks[0].info, "md")
                self.assertEqual(blocks[0].content, body if suffix else body + "\n")

    def test_extract_markdown_keeps_authored_h1_title(self) -> None:
        for heading, expected in (
            ("Release - Linux notes", "Release - Linux notes"),
            ("Use <code>npm</code> now", "Use npm now"),
            ("", "Guide"),
        ):
            h1 = f"<h1>{heading}</h1>" if heading else ""
            html_doc = (
                "<html><head><title>Guide - Alibaba Cloud Linux</title></head>"
                f'<body>{h1}<div class="markdown-body"><p>Body</p></div></body></html>'
            )
            with self.subTest(heading=heading), contextlib.redirect_stdout(io.StringIO()):
                data = self.crawl_docs.extract_markdown(html_doc, "/zh/alinux/faq")
            self.assertEqual(data["title"], expected)

    def test_warning_labels_before_letters_close_before_the_message(self) -> None:
        crawler = self.crawl_docs
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        for markup, expected in (
            (
                "<blockquote><b>重要：</b>Gateway setup</blockquote>",
                "> **重要：** Gateway setup",
            ),
            ("<p><strong>Note:</strong>Restart.</p>", "**Note:** Restart."),
            (
                "<p><b>重要：</b>云盘<b>只能扩容</b>。</p>",
                "**重要：** 云盘**只能扩容**。",
            ),
            ("<p><b>Note:</b> Ready.</p>", "**Note:** Ready."),
            ("<p><b>Note:</b>(optional)</p>", "**Note:**(optional)"),
            ("<h2><b>步骤：</b>配置</h2>", "## 步骤：配置"),
            ("<pre><b>Label:</b>value</pre>", "```\nLabel:value\n```"),
        ):
            with self.subTest(markup=markup):
                html = f'<div class="markdown-body">{markup}</div>'
                content = crawler.extract_markdown(html, "/guide")["content"]
                self.assertEqual(content, expected)

    def test_extract_markdown_supports_fallback_container(self) -> None:
        html_doc = '<html><head><title>Guide</title></head><body><div class="doc-content"><p>Fallback body.</p></div></body></html>'
        with contextlib.redirect_stdout(io.StringIO()):
            data = self.crawl_docs.extract_markdown(html_doc, "/zh/alinux/faq")
        self.assertIsNotNone(data)
        self.assertIn("Fallback body.", data["content"])

    def test_extract_markdown_uses_first_row_as_table_header(self) -> None:
        converter = self.crawl_docs.markdownify
        render = converter.markdownify
        for header in (
            '<tbody><tr><td>Flag</td><td>Meaning</td></tr>',
            '<thead><tr><th>Flag</th><th>Meaning</th></tr></thead><tbody>',
        ):
            html_doc = (
                f'<div class="markdown-body"><table>{header}'
                '<tr><td>mode</td><td>Delivery</td></tr>'
                '<tr><td>limit</td><td>Count</td></tr></tbody></table></div>'
            )
            with self.subTest(header=header), mock.patch.object(
                converter, "markdownify", wraps=render
            ) as convert:
                data = self.crawl_docs.extract_markdown(html_doc, "/zh/alinux/faq")
                # The dependency-free test stub only extracts plain text.
                if render is _simple_markdownify:
                    self.assertIs(convert.call_args.kwargs.get("table_infer_header"), True)
                    continue
                self.assertEqual(
                    data["content"].strip().splitlines(),
                    [
                        "| Flag | Meaning |",
                        "| --- | --- |",
                        "| mode | Delivery |",
                        "| limit | Count |",
                    ],
                )

    def test_extract_markdown_preserves_paragraph_breaks_in_table_cells(self) -> None:
        html_doc = (
            '<div class="markdown-body"><p>Before</p><p>After</p>'
            '<table><tr><td>Tool</td><td>Purpose</td></tr>'
            '<tr><td><p>Read</p>\n<p>Write</p></td>'
            '<td><p>Inspect</p><p> </p><p>Save</p></td></tr>'
            '<tr><td><p>One</p></td><td><p>Only</p></td></tr>'
            '<tr><td><p>A</p>and<p>B</p></td><td>Mixed</td></tr></table></div>'
        )
        # The dependency-free renderer can only check the converter input.
        render = self.crawl_docs.markdownify.markdownify
        convert_page = (
            render if render is _simple_markdownify else self.crawl_docs._convert_guide
        )
        with mock.patch.object(
            self.crawl_docs, "_convert_guide", wraps=convert_page
        ) as convert:
            data = self.crawl_docs.extract_markdown(html_doc, "/zh/alinux/faq")
        self.assertEqual(len(_simple_soup(convert.call_args.args[0]).find_all("br")), 2)
        if render is not _simple_markdownify:
            rows = [
                line for line in data["content"].splitlines() if line.startswith("|")
            ]
            self.assertEqual(len(rows), 5)
            self.assertEqual(
                " ".join(rows[2].split()), "| Read <br> Write | Inspect <br> Save |"
            )
            self.assertEqual(rows[3], "| One | Only |")
            self.assertNotIn("<br>", rows[4])

    def test_crawl_all_docs_preserves_cached_md_on_http_error(self) -> None:
        for code, body, reason in ((502, ERROR_502_HTML, "Bad Gateway"), (404, ERROR_404_HTML, "Not Found")):
            with self.subTest(status_code=code), tempfile.TemporaryDirectory() as tmp:
                ref_dir = Path(tmp)
                cached = ref_dir / "faq.md"
                cached.write_text(CACHED_VALID_MD, encoding="utf-8")
                summary = self._crawl(
                    ref_dir,
                    [("faq", "/zh/alinux/faq")],
                    {"https://help.aliyun.com/zh/alinux/faq": self._response(code, body, reason)},
                )
                self.assertEqual(cached.read_text(encoding="utf-8"), CACHED_VALID_MD)
                self.assertEqual((summary["success_count"], summary["failed_count"]), (0, 1))
                self.assertEqual(summary["results"][0]["status"], "failed")
                on_disk = json.loads((ref_dir / "crawl_summary.json").read_text(encoding="utf-8"))
                self.assertEqual((on_disk["failed_count"], on_disk["results"][0]["status"]), (1, "failed"))

    def test_crawl_all_docs_preserves_cached_md_and_avoids_stub_on_empty_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            cached = ref_dir / "faq.md"
            cached.write_text(CACHED_VALID_MD, encoding="utf-8")
            summary = self._crawl(
                ref_dir,
                [("faq", "/zh/alinux/faq"), ("releasenotes", "/zh/alinux/releasenotes")],
                {
                    "https://help.aliyun.com/zh/alinux/faq": self._response(200, ERROR_502_HTML, "OK"),
                    "https://help.aliyun.com/zh/alinux/releasenotes": self._response(200, EMPTY_CONTAINER_HTML, "OK"),
                },
            )
            self.assertEqual(cached.read_text(encoding="utf-8"), CACHED_VALID_MD)
            self.assertFalse((ref_dir / "releasenotes.md").exists())
            self.assertEqual((summary["success_count"], summary["failed_count"]), (0, 2))
            self.assertEqual([r["status"] for r in summary["results"]], ["failed", "failed"])

    def test_hidden_preview_does_not_shadow_the_visible_guide(self) -> None:
        html = (
            '<div hidden><h1>Preview</h1><div class="markdown-body">Old</div></div>'
            '<h1>Install</h1><div class="markdown-body"><p>Actual steps</p> '
            '<section hidden="hidden"><p hidden>Loading</p>Draft</section>'
            '<p hidden="UNTIL-FOUND">Troubleshooting</p></div>'
        )
        data = self.crawl_docs.extract_markdown(html, "/guide")
        self.assertIsNotNone(data)
        self.assertEqual(data["title"], "Install")
        self.assertEqual(
            data["content"].split(), ["Actual", "steps", "Troubleshooting"]
        )

    def test_hidden_only_article_keeps_cached_instructions(self) -> None:
        html = '<div class="markdown-body"><p hidden>Loading<img src="x.png"></p></div>'
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            cached = ref_dir / "faq.md"
            cached.write_bytes(CACHED_VALID_MD.encode("utf-8"))
            response = self._response(200, html, "OK")
            summary = self._crawl(
                ref_dir,
                [("faq", "/zh/alinux/faq")],
                {"https://help.aliyun.com/zh/alinux/faq": response},
            )
            self.assertEqual(cached.read_bytes(), CACHED_VALID_MD.encode("utf-8"))
            self.assertEqual(summary["results"][0]["status"], "failed")

    def test_templates_do_not_supply_a_guide_article_or_its_instructions(self) -> None:
        html = (
            '<template><h1>Preview</h1><div class="markdown-body">Draft</div></template>'
            '<h1>Install</h1><div class="markdown-body"><p>Actual steps</p>'
            '<template><p>Placeholder</p></template></div>'
        )
        data = self.crawl_docs.extract_markdown(html, "/guide")
        self.assertIsNotNone(data)
        self.assertEqual(data["title"], "Install")
        self.assertEqual(data["content"], "Actual steps")

    def test_template_image_alone_does_not_replace_cached_instructions(self) -> None:
        html = '<div class="markdown-body"><template><img src="/preview.png"></template></div>'
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(self.crawl_docs, "_convert_guide", return_value="![](preview)") as convert,
        ):
            ref_dir = Path(tmp)
            cached = ref_dir / "faq.md"
            cached.write_bytes(CACHED_VALID_MD.encode("utf-8"))
            summary = self._crawl(
                ref_dir,
                [("faq", "/zh/alinux/faq")],
                {"https://help.aliyun.com/zh/alinux/faq": self._response(200, html, "OK")},
            )
            self.assertEqual(cached.read_bytes(), CACHED_VALID_MD.encode("utf-8"))
            convert.assert_not_called()
            self.assertEqual(summary["results"][0]["status"], "failed")

    def test_separator_only_article_does_not_replace_cached_instructions(self) -> None:
        html = '<h1>FAQ</h1><div class="markdown-body"><hr><br><p> </p></div>'
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            cached = ref_dir / "faq.md"
            cached.write_bytes(CACHED_VALID_MD.encode("utf-8"))
            # Real markdownify emits a thematic break for this empty wrapper.
            with mock.patch.object(self.crawl_docs, "_convert_guide", return_value="\n---\n"):
                summary = self._crawl(
                    ref_dir,
                    [("faq", "/zh/alinux/faq")],
                    {"https://help.aliyun.com/zh/alinux/faq": self._response(200, html, "OK")},
                )
            self.assertEqual(cached.read_bytes(), CACHED_VALID_MD.encode("utf-8"))
            self.assertEqual((summary["success_count"], summary["failed_count"]), (0, 1))
            self.assertEqual(summary["results"][0]["status"], "failed")

    def test_image_only_article_stays_eligible_for_conversion(self) -> None:
        html = '<h1>Diagram</h1><div class="markdown-body"><img src="/guide.svg"></div>'
        with mock.patch.object(
            self.crawl_docs, "_convert_guide", return_value="![](https://help.aliyun.com/guide.svg)"
        ) as convert:
            data = self.crawl_docs.extract_markdown(html, "/guide")
        convert.assert_called_once()
        self.assertEqual(data["content"], "![](https://help.aliyun.com/guide.svg)")

    def test_crawl_all_docs_partial_failure_saves_valid_and_preserves_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            cached_bad = ref_dir / "bad.md"
            cached_bad.write_text(CACHED_VALID_MD, encoding="utf-8")
            summary = self._crawl(
                ref_dir,
                [("good", "/zh/alinux/good"), ("bad", "/zh/alinux/bad")],
                {
                    "https://help.aliyun.com/zh/alinux/good": self._response(200, VALID_DOC_HTML, "OK"),
                    "https://help.aliyun.com/zh/alinux/bad": self._response(502, ERROR_502_HTML, "Bad Gateway"),
                },
            )
            good_text = (ref_dir / "good.md").read_text(encoding="utf-8")
            self.assertIn("# FAQ", good_text)
            self.assertIn("Agentic OS", good_text)
            self.assertEqual(cached_bad.read_text(encoding="utf-8"), CACHED_VALID_MD)
            self.assertEqual(list(ref_dir.glob("*.tmp")), [])
            self.assertEqual((summary["success_count"], summary["failed_count"]), (1, 1))
            self.assertEqual({r["filename"]: r["status"] for r in summary["results"]}, {"good": "success", "bad": "failed"})

    def test_conversion_failure_preserves_cache_and_continues(self) -> None:
        for failure in (ValueError, RecursionError):
            with self.subTest(error=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cached = root / "bad.md"
                cached.write_text(CACHED_VALID_MD, encoding="utf-8")
                pages = [("bad", "/bad"), ("next", "/next")]
                replies = {
                    "https://help.aliyun.com" + path: self._response(200, VALID_DOC_HTML, "OK")
                    for _, path in pages
                }
                with mock.patch.object(
                    self.crawl_docs,
                    "_convert_guide",
                    side_effect=[failure("page contents"), "Next page"],
                ):
                    code, error = self._run_main(root, pages, replies)
                self.assertEqual(code, 1)
                self.assertIn("bad.md", error)
                self.assertIn(failure.__name__, error)
                self.assertNotIn("page contents", error)
                self.assertEqual(cached.read_text(encoding="utf-8"), CACHED_VALID_MD)
                self.assertIn("Next page", (root / "next.md").read_text(encoding="utf-8"))
                report = json.loads((root / "crawl_summary.json").read_text(encoding="utf-8"))
                self.assertEqual((report["failed_count"], report["success_count"]), (1, 1))
                self.assertEqual([r["status"] for r in report["results"]], ["failed", "success"])
                self.assertIn(failure.__name__, report["results"][0]["error"])

    def test_invalid_utf8_keeps_cached_page_and_continues(self) -> None:
        # Requests' text property cannot distinguish these two response bodies.
        html = VALID_DOC_HTML.replace("Agentic OS", "Agentic OS \ufffd")
        bad = self._response(200, html, "OK")
        bad.content = bad.content.replace(b"\xef\xbf\xbd", b"\xff")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cached = root / "faq.md"
            cached.write_bytes(CACHED_VALID_MD.encode("utf-8"))
            code, error = self._run_main(
                root,
                [("faq", "/faq"), ("next", "/next")],
                {
                    "https://help.aliyun.com/faq": bad,
                    "https://help.aliyun.com/next": self._response(200, html, "OK"),
                },
            )
            self.assertEqual(code, 1)
            self.assertIn("1/2", error)
            self.assertEqual(cached.read_bytes(), CACHED_VALID_MD.encode("utf-8"))
            self.assertIn(
                "Agentic OS \ufffd", (root / "next.md").read_text(encoding="utf-8")
            )
            report = json.loads(
                (root / "crawl_summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                [r["status"] for r in report["results"]], ["failed", "success"]
            )

    def test_partial_response_preserves_cache_and_continues(self) -> None:
        # HTML parsers close the open tags, so a cut-off page still has content.
        partial = VALID_DOC_HTML[:VALID_DOC_HTML.index("ANOLISA is an")]
        for code, body, reason, saved in (
            (200, VALID_DOC_HTML, "OK", True),
            (206, partial, "Partial Content", False),
            (404, ERROR_404_HTML, "Not Found", False),
        ):
            with self.subTest(status_code=code), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cached = root / "faq.md"
                cached.write_text(CACHED_VALID_MD, encoding="utf-8")
                exit_code, error = self._run_main(
                    root,
                    [("faq", "/faq"), ("next", "/next")],
                    {
                        "https://help.aliyun.com/faq": self._response(code, body, reason),
                        "https://help.aliyun.com/next": self._response(200, VALID_DOC_HTML, "OK"),
                    },
                )
                page = cached.read_text(encoding="utf-8")
                if saved:
                    self.assertIn("ANOLISA is an Agentic OS.", page)
                else:
                    self.assertEqual(page, CACHED_VALID_MD)
                    self.assertIn("1/2", error)
                self.assertEqual(exit_code, 0 if saved else 1)
                self.assertIn("Agentic OS", (root / "next.md").read_text(encoding="utf-8"))
                report = json.loads((root / "crawl_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(report["failed_count"], 0 if saved else 1)
                self.assertEqual(
                    [r["status"] for r in report["results"]],
                    ["success" if saved else "failed", "success"],
                )

    def test_page_write_failure_preserves_target_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "busy.md").mkdir()
            pages = [("busy", "/busy"), ("next", "/next")]
            replies = {
                "https://help.aliyun.com" + path: self._response(200, VALID_DOC_HTML, "OK")
                for _, path in pages
            }
            code, error = self._run_main(root, pages, replies)
            self.assertEqual(code, 1)
            self.assertIn("busy.md", error)
            self.assertIn("1/2", error)
            self.assertTrue((root / "busy.md").is_dir())
            self.assertIn("Agentic OS", (root / "next.md").read_text(encoding="utf-8"))
            self.assertEqual(list(root.glob("*.tmp")), [])
            report = json.loads((root / "crawl_summary.json").read_text(encoding="utf-8"))
            self.assertEqual((report["failed_count"], report["success_count"]), (1, 1))
            self.assertEqual([r["status"] for r in report["results"]], ["failed", "success"])

    def test_save_markdown_file_rejects_empty_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "faq.md"
            target.write_text(CACHED_VALID_MD, encoding="utf-8")
            with self.assertRaises(ValueError):
                self.crawl_docs.save_markdown_file(
                    {"title": "502", "full_url": "https://help.aliyun.com/zh/alinux/faq", "last_modified": "", "content": " \n "},
                    target,
                )
            self.assertEqual(target.read_text(encoding="utf-8"), CACHED_VALID_MD)

    def test_redirected_gbk_progress_keeps_the_full_crawl(self) -> None:
        pages = self.crawl_docs.DOC_URLS
        html = VALID_DOC_HTML.replace("Agentic OS", "Agentic OS ✓")
        for failures in (0, 1):
            responses = [self._response(502, ERROR_502_HTML)] * failures
            responses += [self._response(200, html)] * (len(pages) - failures)
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as tmp:
                with (
                    mock.patch.dict(sys.modules, _build_stub_modules()),
                    mock.patch("requests.get", side_effect=responses),
                    mock.patch("time.sleep"),
                    mock.patch.object(sys, "argv", [str(SCRIPT), "--output-dir", tmp]),
                    io.TextIOWrapper(io.BytesIO(), encoding="gbk", errors="strict") as stdout,
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path(str(SCRIPT), run_name="__main__")
                    self.assertEqual(stdout.encoding, "gbk")
                self.assertEqual(result.exception.code, failures)
                summary = json.loads((Path(tmp) / "crawl_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["success_count"], len(pages) - failures)
                self.assertEqual(summary["failed_count"], failures)
                last = Path(tmp) / f"{pages[-1][0]}.md"
                self.assertIn("Agentic OS ✓", last.read_text(encoding="utf-8"))

    def test_summary_write_failure_returns_nonzero_without_claiming_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "crawl_summary.json").mkdir()
            replies = {"https://help.aliyun.com/zh/alinux/faq": self._response(200, VALID_DOC_HTML, "OK")}
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(self.crawl_docs, "DOC_URLS", [("faq", "/zh/alinux/faq")]),
                mock.patch.object(self.crawl_docs.requests, "get", side_effect=lambda url, **_kw: replies[url]),
                mock.patch.object(self.crawl_docs.time, "sleep"),
                mock.patch.object(sys, "argv", ["crawl_docs.py", "--output-dir", str(root)]),
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                rc = self.crawl_docs.main()
            self.assertEqual(rc, 1, "main() must exit 1 when crawl_summary.json cannot be saved")
            self.assertIn("Cannot save crawl_summary.json:", stderr.getvalue())
            self.assertNotIn("摘要已保存", stdout.getvalue())
            self.assertIn("Agentic OS", (root / "faq.md").read_text(encoding="utf-8"))
            self.assertTrue((root / "crawl_summary.json").is_dir() and not list(root.glob("*.tmp")))

    def test_main_returns_nonzero_on_failure_and_zero_on_full_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            rc_fail, err_fail = self._run_main(
                ref_dir,
                [("faq", "/zh/alinux/faq")],
                {"https://help.aliyun.com/zh/alinux/faq": self._response(502, ERROR_502_HTML, "Bad Gateway")},
            )
            self.assertEqual(rc_fail, 1)
            self.assertTrue(err_fail.strip())
            self.assertIn("  - faq: 获取页面失败", err_fail)

            rc_partial, err_partial = self._run_main(
                ref_dir,
                [("good", "/zh/alinux/good"), ("bad", "/zh/alinux/bad")],
                {
                    "https://help.aliyun.com/zh/alinux/good": self._response(200, VALID_DOC_HTML, "OK"),
                    "https://help.aliyun.com/zh/alinux/bad": self._response(404, ERROR_404_HTML, "Not Found"),
                },
            )
            self.assertEqual(rc_partial, 1)
            self.assertIn("1/2", err_partial)
            self.assertIn("  - bad: 获取页面失败", err_partial)
            self.assertNotIn("  - good:", err_partial)

            rc_ok, err_ok = self._run_main(
                ref_dir,
                [("faq", "/zh/alinux/faq")],
                {"https://help.aliyun.com/zh/alinux/faq": self._response(200, VALID_DOC_HTML, "OK")},
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(err_ok, "")

    def test_main_rejects_blank_whitespace_and_nul_output_dir_without_crawling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            workdir, home = Path(td).resolve() / "cwd", Path(td).resolve() / "home"
            workdir.mkdir(); home.mkdir()
            for bad_value in ("", "   ", "\t\n", "bad\x00dir"):
                stderr, old_cwd = io.StringIO(), os.getcwd()
                with self.subTest(output_dir=repr(bad_value)):
                    with mock.patch.object(Path, "home", return_value=home), mock.patch.object(self.crawl_docs.requests, "get") as get_mock, mock.patch.object(sys, "argv", ["crawl_docs.py", "--output-dir", bad_value]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                        try:
                            os.chdir(workdir)
                            rc = self.crawl_docs.main()
                        finally:
                            os.chdir(old_cwd)
                    self.assertEqual(rc, 1, f"expected exit code 1 for invalid --output-dir={bad_value!r}")
                    self.assertIn("--output-dir", stderr.getvalue())
                    self.assertNotIn("Traceback", stderr.getvalue())
                    get_mock.assert_not_called()
                    self.assertEqual(list(workdir.iterdir()), [], "invalid --output-dir must not create entries in cwd")


class CrawlDocsNestedListTailTests(unittest.TestCase):
    """Regression tests for content after a nested list inside a list item."""

    def _crawler(self):
        crawler = _load_crawl_docs()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        return crawler

    def _content(self, crawler, fragment: str) -> str:
        html = f'<div class="markdown-body">{fragment}</div>'
        return crawler.extract_markdown(html, "/guide")["content"]

    def test_next_visible_sibling_skips_empty_inline_nodes(self) -> None:
        crawler = _load_crawl_docs()
        root = _simple_soup("<li>a<ul><li>b</li></ul><span></span>   <div>block</div></li>")
        nested = root.find("li").find("ul")
        sibling = crawler._next_visible_sibling(nested)
        self.assertEqual(sibling.name, "div")
        self.assertFalse(crawler._is_inline_node(sibling))

        root = _simple_soup("<li>a<ul><li>b</li></ul><span></span>tail</li>")
        nested = root.find("li").find("ul")
        sibling = crawler._next_visible_sibling(nested)
        self.assertEqual(sibling, "tail")
        self.assertTrue(crawler._is_inline_node(sibling))

        self.assertTrue(crawler._renders_nothing(_simple_soup("<video></video>").find("video")))
        self.assertFalse(
            crawler._renders_nothing(_simple_soup('<video><source src="/v.mp4"></video>').find("video"))
        )
        self.assertFalse(
            crawler._renders_nothing(_simple_soup('<video poster="/p.png"></video>').find("video"))
        )
        self.assertFalse(crawler._renders_nothing(_simple_soup("<video>T</video>").find("video")))
        self.assertFalse(
            crawler._renders_nothing(_simple_soup('<span><video poster="/p.png"></video></span>').find("span"))
        )
        self.assertFalse(crawler._renders_nothing(_simple_soup("<img>").find("img")))
        self.assertFalse(crawler._renders_nothing(_simple_soup("<q></q>").find("q")))
        self.assertTrue(crawler._renders_nothing(_simple_soup("<sub></sub>").find("sub")))
        self.assertFalse(crawler._renders_nothing(_simple_soup("<sub> </sub>").find("sub")))

    def test_inline_text_after_nested_list_stays_in_parent_item(self) -> None:
        crawler = self._crawler()
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        content = self._content(crawler, "<ul><li>a<ul><li>b</li></ul>tail</li></ul>")
        self.assertEqual(content, "- a\n  - b\n\n  tail")
        rendered = _simple_soup(MarkdownIt().render(content))
        outer = rendered.find("ul").find("li")
        paragraphs = [
            child.get_text()
            for child in outer.children
            if isinstance(child, _SimpleTag) and child.name == "p"
        ]
        self.assertEqual(paragraphs, ["a", "tail"])
        nested = outer.find("ul").find("li")
        self.assertEqual(nested.get_text(), "b")

    def test_inline_siblings_after_nested_list_are_separated(self) -> None:
        crawler = self._crawler()
        for sibling, expected in (
            ("<code>x</code>", "`x`"),
            ("<strong>bold</strong>", "**bold**"),
            ('<a href="/x">link</a>', "[link](https://help.aliyun.com/x)"),
            ('<img src="/a.png" alt="pic">', "![pic](https://help.aliyun.com/a.png)"),
            ('<img src="" alt="x">', "![x]()"),
            ('<video poster="/p.png"></video>', "![](https://help.aliyun.com/p.png)"),
            ("<video>T</video>", "T"),
            ('<video src="/v.mp4"></video>', "[](https://help.aliyun.com/v.mp4)"),
            (
                '<span><video poster="/p.png"></video></span>',
                "![](https://help.aliyun.com/p.png)",
            ),
            ("<video></video>tail", "tail"),
            ("<q></q>", '""'),
            ("<sub> </sub>", "<sub> </sub>"),
            ("<span>s</span>", "s"),
            ("<span></span>tail", "tail"),
            ("<!-- c -->tail", "tail"),
            ("   tail", "tail"),
        ):
            with self.subTest(sibling=sibling):
                content = self._content(
                    crawler, f"<ul><li>a<ul><li>b</li></ul>{sibling}</li></ul>"
                )
                self.assertEqual(content, f"- a\n  - b\n\n  {expected}")

    def test_ordered_and_deeply_nested_list_tails_are_separated(self) -> None:
        crawler = self._crawler()
        self.assertEqual(
            self._content(crawler, "<ul><li>a<ol><li>b</li></ol>tail</li></ul>"),
            "- a\n  1. b\n\n  tail",
        )
        self.assertEqual(
            self._content(
                crawler,
                "<ul><li>a<ul><li>b<ul><li>c</li></ul>tail2</li></ul>tail1</li></ul>",
            ),
            "- a\n  - b\n    - c\n\n    tail2\n\n  tail1",
        )

    def test_inline_wrapped_nested_list_tail_stays_in_parent_item(self) -> None:
        crawler = self._crawler()
        for fragment in (
            "<ul><li>a<span><ul><li>b</li></ul></span>tail</li></ul>",
            "<ul><li>a<span><span><ul><li>b</li></ul></span></span>tail</li></ul>",
            "<ul><li>a<span><ul><li>b</li></ul> </span>tail</li></ul>",
            "<ol><li>a<span><ol><li>b</li></ol></span>tail</li></ol>",
        ):
            with self.subTest(fragment=fragment):
                content = self._content(crawler, fragment)
                self.assertIn("\n\n", content)
                self.assertTrue(content.endswith("tail"), content)
                self.assertNotIn("btail", content)

    def test_list_layout_without_inline_tail_is_unchanged(self) -> None:
        crawler = self._crawler()
        for fragment, expected in (
            ("<ul><li>a</li><li>b</li></ul>", "- a\n- b"),
            ("<ol><li>a</li><li>b</li></ol>", "1. a\n2. b"),
            ("<ul><li>a<ul><li>b</li></ul></li></ul>", "- a\n  - b"),
            ("<ul><li>a<ul></ul>tail</li></ul>", "- a\n\n  tail"),
            ("<ul><li>a<ul><li>b</li></ul><ul><li>c</li></ul></li></ul>", "- a\n  - b\n  - c"),
            ("<ul><li>a</li></ul>tail", "- a\n\ntail"),
            ("<ul><li>a<ul><li>b</li></ul><div>tail</div></li></ul>", "- a\n  - b\n\n  tail"),
            ("<ul><li>a<ul><li>b</li></ul><p>tail</p></li></ul>", "- a\n  - b\n\n  tail"),
            ("<ul><li>a<ul><li>b</li></ul><blockquote>q</blockquote></li></ul>", "- a\n  - b\n  > q"),
        ):
            with self.subTest(fragment=fragment):
                self.assertEqual(self._content(crawler, fragment), expected)


if __name__ == "__main__":
    unittest.main()
