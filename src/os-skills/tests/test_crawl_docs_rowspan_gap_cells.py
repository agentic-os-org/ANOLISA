#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for rowspan gap-cell creation across BeautifulSoup 4 versions.

In BeautifulSoup 4 prior to 4.15.0, ``new_tag()`` exists only on
``BeautifulSoup`` and not on ``bs4.element.Tag``; evaluating ``row.new_tag``
invokes ``Tag.__getattr__("new_tag") -> self.find("new_tag") -> None`` (or a
descendant ``<new_tag>`` element), causing ``_insert_gap_cells()`` to fail with
``TypeError: 'NoneType' object is not callable``. Even in 4.15.0+, calling
``row.new_tag()`` on a detached ``Tag`` subtree raises ``ValueError`` unless
the ``BeautifulSoup`` factory is passed.

This module verifies ``_insert_gap_cells()``, ``_expand_row_spans()``,
``extract_markdown()``, and ``crawl_all_docs()`` with both:
- a stdlib-only BS4 < 4.15 faithful ``_Tag`` / ``_Soup`` stub (always runs), and
- real ``bs4.BeautifulSoup`` when ``beautifulsoup4`` is installed.
"""

from __future__ import annotations

import contextlib
import html as html_lib
import html.parser
import importlib.util
import io
import json
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# Avoid writing .pyc files into tracked skill directories.
sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py"
)

try:
    import bs4 as _REAL_BS4
except ImportError:
    _REAL_BS4 = None

BS4_AVAILABLE = _REAL_BS4 is not None


class _NavigableText(str):
    """Minimal BS4 NavigableString stand-in."""

    def __new__(cls, value: str, parent: _Tag | None = None):
        node = super().__new__(cls, value)
        node.parent = parent
        return node

    @property
    def previous_sibling(self):
        if self.parent is None:
            return None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        return siblings[idx - 1] if idx > 0 else None

    @property
    def next_sibling(self):
        if self.parent is None:
            return None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        return siblings[idx + 1] if idx + 1 < len(siblings) else None

    def extract(self):
        if self.parent is not None:
            siblings = self.parent.contents
            for idx, item in enumerate(siblings):
                if item is self:
                    del siblings[idx]
                    break
            self.parent = None
        return self

    def replace_with(self, value) -> None:
        assert self.parent is not None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        if isinstance(value, _Tag):
            value.extract()
            value.parent = self.parent
            siblings[idx] = value
        else:
            siblings[idx] = _NavigableText(str(value), self.parent)
        self.parent = None


class _Tag:
    """BS4 < 4.15 faithful Tag stub: has NO new_tag(); unknown attrs call find()."""

    def __init__(
        self,
        name: str,
        attrs: dict[str, str] | None = None,
        parent: _Tag | None = None,
    ) -> None:
        self.name = name
        self.attrs: dict[str, str] = dict(attrs or {})
        self.parent = parent
        self.contents: list[_Tag | _NavigableText] = []

    @property
    def children(self):
        return iter(self.contents)

    def __getattr__(self, name: str):
        # Match bs4 < 4.15 Tag.__getattr__: unknown non-dunder attributes
        # delegate to self.find(name), returning None or a child Tag.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return self.find(name)

    def __call__(self, *args, **kwargs):
        # Match bs4 Tag.__call__: calling a Tag runs find_all().
        return self.find_all(*args, **kwargs)

    def get(self, key: str, default=None):
        return self.attrs.get(key, default)

    def has_attr(self, key: str) -> bool:
        return key in self.attrs

    def __getitem__(self, key: str):
        return self.attrs[key]

    def __setitem__(self, key: str, value: str) -> None:
        self.attrs[key] = value

    def __delitem__(self, key: str) -> None:
        del self.attrs[key]

    def __copy__(self) -> _Tag:
        clone = _Tag(self.name, dict(self.attrs), parent=None)
        for child in self.contents:
            if isinstance(child, _Tag):
                child_copy = child.__copy__()
                child_copy.parent = clone
                clone.contents.append(child_copy)
            else:
                clone.contents.append(_NavigableText(str(child), clone))
        return clone

    def _wrap_child(self, node) -> _Tag | _NavigableText:
        if isinstance(node, _Tag):
            if node.parent is not None:
                node.extract()
            node.parent = self
            return node
        if isinstance(node, _NavigableText):
            if node.parent is not None:
                node.extract()
            node.parent = self
            return node
        return _NavigableText(str(node), self)

    def append(self, child) -> None:
        self.contents.append(self._wrap_child(child))

    def extend(self, children) -> None:
        for child in list(children):
            self.append(child)

    def extract(self) -> _Tag:
        if self.parent is not None:
            siblings = self.parent.contents
            for idx, item in enumerate(siblings):
                if item is self:
                    del siblings[idx]
                    break
            self.parent = None
        return self

    def decompose(self) -> None:
        self.extract()
        self.contents.clear()

    def insert_before(self, node) -> None:
        assert self.parent is not None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        siblings.insert(idx, self.parent._wrap_child(node))

    def insert_after(self, node) -> None:
        assert self.parent is not None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        siblings.insert(idx + 1, self.parent._wrap_child(node))

    def replace_with(self, node) -> _Tag:
        assert self.parent is not None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        siblings[idx] = self.parent._wrap_child(node)
        self.parent = None
        return self

    @property
    def previous_sibling(self):
        if self.parent is None:
            return None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        return siblings[idx - 1] if idx > 0 else None

    @property
    def next_sibling(self):
        if self.parent is None:
            return None
        siblings = self.parent.contents
        idx = next(i for i, item in enumerate(siblings) if item is self)
        return siblings[idx + 1] if idx + 1 < len(siblings) else None

    def _matches(self, name=None, attrs=None, class_=None) -> bool:
        if name is not None:
            if isinstance(name, (list, tuple, set)):
                if not any(self._matches(name=item) for item in name):
                    return False
            elif hasattr(name, "search"):
                if not name.search(self.name):
                    return False
            elif self.name != name:
                return False
        if class_ is not None:
            classes = self.attrs.get("class", "").split()
            if class_ not in classes:
                return False
        if attrs is not None:
            for key, val in attrs.items():
                if self.attrs.get(key) != val:
                    return False
        return True

    def find_all(
        self, name=None, attrs=None, class_=None, recursive: bool = True
    ) -> list[_Tag]:
        found: list[_Tag] = []
        for child in self.contents:
            if isinstance(child, _Tag):
                if child._matches(name=name, attrs=attrs, class_=class_):
                    found.append(child)
                if recursive:
                    found.extend(
                        child.find_all(
                            name=name, attrs=attrs, class_=class_, recursive=True
                        )
                    )
        return found

    def find(
        self, name=None, attrs=None, class_=None, recursive: bool = True
    ) -> _Tag | None:
        matches = self.find_all(
            name=name, attrs=attrs, class_=class_, recursive=recursive
        )
        return matches[0] if matches else None

    def find_parent(self, name=None) -> _Tag | None:
        cur = self.parent
        while cur is not None:
            if cur.name != "[document]" and cur._matches(name=name):
                return cur
            cur = cur.parent
        return None

    def get_text(self, strip: bool = False) -> str:
        text = "".join(
            str(c) if isinstance(c, str) else c.get_text(False)
            for c in self.contents
        )
        return text.strip() if strip else text

    def __str__(self) -> str:
        inner = "".join(
            html_lib.escape(str(c), quote=False) if isinstance(c, str) else str(c)
            for c in self.contents
        )
        if self.name == "[document]":
            return inner
        attrs = "".join(
            f' {k}="{html_lib.escape(str(v), quote=True)}"'
            for k, v in self.attrs.items()
        )
        if self.name in _StubSoupParser.VOID_TAGS and not inner:
            return f"<{self.name}{attrs}/>"
        return f"<{self.name}{attrs}>{inner}</{self.name}>"


class _Soup(_Tag):
    """BS4-faithful BeautifulSoup document root: the ONLY object with new_tag()."""

    def __init__(self) -> None:
        super().__init__("[document]", {}, parent=None)
        self.new_tag_calls: list[str] = []

    def new_tag(self, name: str, attrs: dict[str, str] | None = None, **kwattrs) -> _Tag:
        self.new_tag_calls.append(name)
        merged: dict[str, str] = {}
        if attrs:
            merged.update({k: str(v) for k, v in attrs.items()})
        if kwattrs:
            merged.update({k: str(v) for k, v in kwattrs.items()})
        return _Tag(name, merged, parent=None)


class _StubSoupParser(html.parser.HTMLParser):
    VOID_TAGS = {"meta", "br", "hr", "img", "input", "link", "base"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Soup()
        self._stack: list[_Tag] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Tag(tag, {k: (v or "") for k, v in attrs}, parent=self._stack[-1])
        self._stack[-1].contents.append(node)
        if tag not in self.VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].name == tag:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        parent = self._stack[-1]
        parent.contents.append(_NavigableText(data, parent))


def _parse_stub_soup(markup: str, _parser: str = "html.parser") -> _Soup:
    parser = _StubSoupParser()
    parser.feed(markup)
    return parser.root


def _render_inline_cell(node: _Tag) -> str:
    """Serialize a table cell's inline content, keeping <br> tags literal."""
    parts: list[str] = []
    for child in node.contents:
        if isinstance(child, str):
            parts.append(str(child))
        elif child.name == "br":
            parts.append("<br>")
        else:
            parts.append(_render_inline_cell(child))
    return "".join(parts).strip()


class _StubMarkdownConverter:
    """Minimal table-aware markdownify stand-in matching GuideConverter hooks."""

    def __init__(self, **_options) -> None:
        pass

    def convert_td(self, el, text: str, *args, **kwargs) -> str:
        return text

    def convert_th(self, el, text: str, *args, **kwargs) -> str:
        return text

    def convert(self, html_text: str) -> str:
        doc = _parse_stub_soup(html_text)
        tables = doc.find_all("table")
        if not tables:
            return doc.get_text(strip=True)
        blocks: list[str] = []
        for table in tables:
            lines: list[str] = []
            for row_idx, row in enumerate(table.find_all("tr")):
                cells: list[str] = []
                for cell in [c for c in row.contents if isinstance(c, _Tag) and c.name in ("td", "th")]:
                    raw = _render_inline_cell(cell)
                    handler = self.convert_th if cell.name == "th" else self.convert_td
                    rendered = handler(cell, raw)
                    cells.append(rendered)
                    try:
                        colspan = max(1, int(cell.get("colspan") or "1"))
                    except ValueError:
                        colspan = 1
                    for _ in range(colspan - 1):
                        cells.append("")
                lines.append("| " + " | ".join(cells) + " |")
                if row_idx == 0 and cells:
                    lines.append("| " + " | ".join(["---"] * len(cells)) + " |")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)


def _markdown_table_rows(content: str) -> list[list[str]]:
    """Extract cell lists from Markdown table lines, skipping header separators."""
    rows: list[list[str]] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or not stripped.endswith("|"):
            continue
        inner = stripped[1:-1]
        parts = [cell.strip() for cell in re.split(r"(?<!\\)\|", inner)]
        if parts and all(re.fullmatch(r"-+", cell) for cell in parts):
            continue
        rows.append(parts)
    return rows


def _make_requests_stub() -> tuple[types.ModuleType, types.ModuleType]:
    req = types.ModuleType("requests")
    exc = types.ModuleType("requests.exceptions")
    exc.RequestException = Exception
    exc.HTTPError = Exception
    req.exceptions = exc
    req.RequestException = Exception
    req.HTTPError = Exception
    req.get = None
    return req, exc


def _make_markdownify_stub() -> types.ModuleType:
    md_mod = types.ModuleType("markdownify")
    md_mod.MarkdownConverter = _StubMarkdownConverter
    md_mod.markdownify = (
        lambda html_text, **opts: _StubMarkdownConverter(**opts).convert(html_text)
    )
    return md_mod


def _load_crawl_docs(module_name: str, use_real_bs4: bool = False):
    req, req_exc = _make_requests_stub()
    overrides: dict[str, types.ModuleType] = {
        "requests": req,
        "requests.exceptions": req_exc,
    }
    if use_real_bs4:
        assert _REAL_BS4 is not None
        overrides["bs4"] = _REAL_BS4
        try:
            import markdownify as real_md
            overrides["markdownify"] = real_md
        except ImportError:
            overrides["markdownify"] = _make_markdownify_stub()
    else:
        bs4_mod = types.ModuleType("bs4")
        bs4_mod.BeautifulSoup = _parse_stub_soup
        overrides["bs4"] = bs4_mod
        overrides["markdownify"] = _make_markdownify_stub()

    with mock.patch.dict(sys.modules, overrides):
        spec = importlib.util.spec_from_file_location(module_name, SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        return module


def _table_rows_from_soup(body) -> list[list[tuple[str, str]]]:
    """Return [(tag_name, text), ...] for every row of the first table in body."""
    table = body.find("table")
    assert table is not None
    rows: list[list[tuple[str, str]]] = []
    for row in table.find_all("tr", recursive=False) or table.find_all("tr"):
        cells = [
            (child.name, child.get_text(strip=True))
            for child in row.children
            if getattr(child, "name", None) in ("td", "th")
        ]
        rows.append(cells)
    return rows


class CrawlDocsRowSpanGapCellsTests(unittest.TestCase):
    """Tests using a BS4 < 4.15 faithful stub where Tag has NO new_tag()."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawler = _load_crawl_docs(
            "anolisa_crawl_docs_gap_cells_stub", use_real_bs4=False
        )

    def test_stub_tag_mirrors_bs4_pre_415_missing_new_tag(self) -> None:
        soup = _parse_stub_soup("<table><tr><td>A</td></tr></table>")
        row = soup.find("tr")
        self.assertIsNone(row.new_tag)
        with self.assertRaises(TypeError):
            row.new_tag("td")

    def test_extract_markdown_empty_row_before_carried_rowspan(self) -> None:
        page = (
            "<html><head><title>Table</title></head><body><h1>Table</h1>"
            '<div class="markdown-body">'
            "<table>"
            "<tr><th>H1</th><th>H2</th></tr>"
            '<tr><td>A</td><td rowspan="2">B</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div></body></html>"
        )
        result = self.crawler.extract_markdown(page, "/zh/alinux/table")
        self.assertIsNotNone(result)
        self.assertEqual(
            _markdown_table_rows(result["content"]),
            [["H1", "H2"], ["A", "B"], ["", "B"]],
        )

    def test_expand_row_spans_empty_row_preserves_carried_tag_name(self) -> None:
        soup = _parse_stub_soup(
            "<table>"
            '<tr><th>A</th><th rowspan="2">B</th></tr>'
            "<tr></tr>"
            "</table>"
        )
        self.crawler._expand_row_spans(soup, soup)
        self.assertEqual(
            _table_rows_from_soup(soup),
            [[("th", "A"), ("th", "B")], [("th", ""), ("th", "B")]],
        )
        self.assertEqual(soup.new_tag_calls, ["th"])

    def test_extract_markdown_colspan_partial_short_row_before_carried_rowspan(
        self,
    ) -> None:
        page = (
            "<html><head><title>Colspan</title></head><body><h1>Colspan</h1>"
            '<div class="markdown-body">'
            "<table>"
            "<tr><th>H1</th><th>H2</th><th>H3</th></tr>"
            '<tr><td colspan="2">A</td><td rowspan="2">B</td></tr>'
            "<tr><td>C</td></tr>"
            "</table>"
            "</div></body></html>"
        )
        result = self.crawler.extract_markdown(page, "/zh/alinux/colspan")
        self.assertIsNotNone(result)
        self.assertEqual(
            _markdown_table_rows(result["content"]),
            [["H1", "H2", "H3"], ["A", "", "B"], ["C", "", "B"]],
        )

    def test_insert_gap_cells_before_existing_cell_with_and_without_soup(self) -> None:
        soup = _parse_stub_soup("<table><tr><td>tail</td></tr></table>")
        row = soup.find("tr")
        tail = row.find("td")
        self.crawler._insert_gap_cells(row, 2, "td", before=tail, soup=soup)
        self.assertEqual(
            [(c.name, c.get_text()) for c in row.contents if isinstance(c, _Tag)],
            [("td", ""), ("td", ""), ("td", "tail")],
        )

        # Without explicit soup, _insert_gap_cells walks .parent to _Soup.
        soup2 = _parse_stub_soup("<table><tr><td>tail</td></tr></table>")
        row2 = soup2.find("tr")
        tail2 = row2.find("td")
        self.crawler._insert_gap_cells(row2, 1, "th", before=tail2)
        self.assertEqual(
            [(c.name, c.get_text()) for c in row2.contents if isinstance(c, _Tag)],
            [("th", ""), ("td", "tail")],
        )
        self.assertEqual(soup2.new_tag_calls, ["th"])

        # Zero count is a no-op and does not allocate tags.
        self.crawler._insert_gap_cells(row2, 0, "td", before=tail2)
        self.assertEqual(soup2.new_tag_calls, ["th"])

    def test_extract_markdown_nested_table_with_gap_cells(self) -> None:
        page = (
            "<html><head><title>Nested</title></head><body><h1>Nested</h1>"
            '<div class="markdown-body">'
            "<table>"
            "<tr><th>Outer</th><th>Detail</th></tr>"
            '<tr><td>Row1</td><td rowspan="2">'
            "<table>"
            '<tr><td>inA</td><td rowspan="2">inB</td></tr>'
            "<tr></tr>"
            "</table>"
            "</td></tr>"
            "<tr></tr>"
            "</table>"
            "</div></body></html>"
        )
        result = self.crawler.extract_markdown(page, "/zh/alinux/nested")
        self.assertIsNotNone(result)
        rows = _markdown_table_rows(result["content"])
        self.assertEqual(len(rows), 3, result["content"])
        self.assertEqual(rows[0], ["Outer", "Detail"])
        self.assertEqual(rows[1][0], "Row1")
        self.assertEqual(rows[2][0], "")
        # Carried nested table cell was expanded (with inner gap cell) and flattened.
        self.assertEqual(rows[1][1], rows[2][1])
        self.assertEqual(rows[1][1], r"inA \| inB<br> \| inB")

    def test_expand_row_spans_single_arg_walks_parent_to_soup(self) -> None:
        soup = _parse_stub_soup(
            '<div class="markdown-body">'
            "<table>"
            '<tr><td>A</td><td rowspan="2">B</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div>"
        )
        body = soup.find("div", class_="markdown-body")
        self.assertIsNot(body, soup)
        # Backward-compatible 1-arg call on a Tag subtree (without soup arg).
        self.crawler._expand_row_spans(body)
        self.assertEqual(
            _table_rows_from_soup(body),
            [[("td", "A"), ("td", "B")], [("td", ""), ("td", "B")]],
        )
        self.assertEqual(soup.new_tag_calls, ["td"])

    def test_expand_row_spans_ignores_child_new_tag_element(self) -> None:
        # In bs4 < 4.15, Tag.__getattr__("new_tag") returns a descendant
        # <new_tag> element which is callable via Tag.__call__ == find_all().
        soup = _parse_stub_soup(
            '<div class="markdown-body">'
            "<table>"
            '<tr><td colspan="2">A</td><td rowspan="2">B</td></tr>'
            "<tr><td><new_tag>literal</new_tag></td></tr>"
            "</table>"
            "</div>"
        )
        body = soup.find("div", class_="markdown-body")
        row = body.find_all("tr")[1]
        self.assertTrue(callable(getattr(row, "new_tag", None)))
        self.crawler._expand_row_spans(body)
        self.assertEqual(
            _table_rows_from_soup(body),
            [[("td", "A"), ("td", "B")], [("td", "literal"), ("td", ""), ("td", "B")]],
        )
        self.assertEqual(soup.new_tag_calls, ["td"])

    def test_expand_row_spans_detached_tag_uses_explicit_soup_or_raises_clearly(
        self,
    ) -> None:
        soup = _parse_stub_soup(
            '<div class="markdown-body">'
            "<table>"
            '<tr><td>A</td><td rowspan="2">B</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div>"
        )
        detached = soup.find("div", class_="markdown-body").extract()
        self.assertIsNone(detached.parent)
        self.crawler._expand_row_spans(detached, soup)
        self.assertEqual(
            _table_rows_from_soup(detached),
            [[("td", "A"), ("td", "B")], [("td", ""), ("td", "B")]],
        )

        soup2 = _parse_stub_soup(
            '<div class="markdown-body">'
            "<table>"
            '<tr><td>A</td><td rowspan="2">B</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div>"
        )
        detached2 = soup2.find("div", class_="markdown-body").extract()
        with self.assertRaisesRegex(TypeError, "BeautifulSoup"):
            self.crawler._expand_row_spans(detached2)

    def test_crawl_all_docs_succeeds_with_short_row_rowspan_table(self) -> None:
        pages = {
            "/zh/alinux/table-page": (
                "<html><head><title>Table Page</title></head>"
                '<body><h1>Table Page</h1><div class="markdown-body">'
                "<table>"
                "<tr><th>Col1</th><th>Col2</th></tr>"
                '<tr><td>A</td><td rowspan="2">B</td></tr>'
                "<tr></tr>"
                "</table>"
                "</div></body></html>"
            ),
            "/zh/alinux/plain-page": (
                "<html><head><title>Plain Page</title></head>"
                '<body><h1>Plain Page</h1><div class="markdown-body">'
                "<p>Following page still crawled.</p>"
                "</div></body></html>"
            ),
        }
        doc_urls = [
            ("table-page", "/zh/alinux/table-page"),
            ("plain-page", "/zh/alinux/plain-page"),
        ]

        def fake_get_page(url, final_urls=None):
            if final_urls is not None:
                final_urls[url] = self.crawler.BASE_URL + url
            return pages[url]

        with tempfile.TemporaryDirectory() as tmpdir:
            ref_dir = Path(tmpdir)
            stdout = io.StringIO()
            with mock.patch.object(self.crawler, "DOC_URLS", doc_urls):
                with mock.patch.object(
                    self.crawler, "get_page_content", side_effect=fake_get_page
                ):
                    with mock.patch.object(self.crawler.time, "sleep"):
                        with contextlib.redirect_stdout(stdout):
                            summary = self.crawler.crawl_all_docs(ref_dir)

            self.assertEqual(summary["total_docs"], 2)
            self.assertEqual(summary["success_count"], 2)
            self.assertEqual(summary["failed_count"], 0)
            table_md = (ref_dir / "table-page.md").read_text(encoding="utf-8")
            plain_md = (ref_dir / "plain-page.md").read_text(encoding="utf-8")
            summary_data = json.loads(
                (ref_dir / "crawl_summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                _markdown_table_rows(table_md),
                [["Col1", "Col2"], ["A", "B"], ["", "B"]],
            )
            self.assertIn("Following page still crawled.", plain_md)
            self.assertEqual(summary_data["success_count"], 2)


@unittest.skipUnless(BS4_AVAILABLE, "requires beautifulsoup4")
class CrawlDocsRealBs4RowSpanGapCellsTests(unittest.TestCase):
    """Tests against the real installed bs4.BeautifulSoup."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawler = _load_crawl_docs(
            "anolisa_crawl_docs_gap_cells_real_bs4", use_real_bs4=True
        )

    @contextlib.contextmanager
    def _forbid_tag_new_tag(self):
        """Ensure gap cells use BeautifulSoup.new_tag, not PageElement.new_tag (bs4 >= 4.15)."""
        if hasattr(_REAL_BS4.element.PageElement, "new_tag"):
            def _forbid(*_args, **_kwargs):
                raise AssertionError(
                    "must call BeautifulSoup.new_tag(), not PageElement/Tag.new_tag()"
                )
            with mock.patch.object(
                _REAL_BS4.element.PageElement, "new_tag", side_effect=_forbid
            ):
                yield
        else:
            yield

    def test_real_bs4_extract_markdown_short_and_empty_row_gap_cells(self) -> None:
        page = (
            "<html><head><title>Real BS4</title></head><body><h1>Real BS4</h1>"
            '<div class="markdown-body">'
            "<table>"
            "<tr><th>H1</th><th>H2</th><th>H3</th></tr>"
            '<tr><td colspan="2">A</td><td rowspan="2">B</td></tr>'
            "<tr><td>C</td></tr>"
            '<tr><td>D</td><td rowspan="2">E</td><td>F</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div></body></html>"
        )
        with self._forbid_tag_new_tag():
            result = self.crawler.extract_markdown(page, "/zh/alinux/real-bs4")
        self.assertIsNotNone(result)
        self.assertEqual(
            _markdown_table_rows(result["content"]),
            [
                ["H1", "H2", "H3"],
                ["A", "", "B"],
                ["C", "", "B"],
                ["D", "E", "F"],
                ["", "E"],
            ],
        )

    def test_real_bs4_single_arg_expand_row_spans_on_tag_subtree(self) -> None:
        soup = _REAL_BS4.BeautifulSoup(
            '<div class="markdown-body">'
            "<table>"
            '<tr><td>A</td><td rowspan="2">B</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div>",
            "html.parser",
        )
        body = soup.find("div", class_="markdown-body")
        with self._forbid_tag_new_tag():
            self.crawler._expand_row_spans(body)
        self.assertEqual(
            _table_rows_from_soup(body),
            [[("td", "A"), ("td", "B")], [("td", ""), ("td", "B")]],
        )

    def test_real_bs4_detached_tag_with_explicit_soup(self) -> None:
        soup = _REAL_BS4.BeautifulSoup(
            '<div class="markdown-body">'
            "<table>"
            '<tr><td>A</td><td rowspan="2">B</td></tr>'
            "<tr></tr>"
            "</table>"
            "</div>",
            "html.parser",
        )
        detached = soup.find("div", class_="markdown-body").extract()
        self.assertIsNone(detached.parent)
        with self._forbid_tag_new_tag():
            self.crawler._expand_row_spans(detached, soup)
        self.assertEqual(
            _table_rows_from_soup(detached),
            [[("td", "A"), ("td", "B")], [("td", ""), ("td", "B")]],
        )


if __name__ == "__main__":
    unittest.main()
