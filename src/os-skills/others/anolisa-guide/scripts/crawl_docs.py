#!/usr/bin/env python3
"""
ANOLISA 文档爬取脚本
使用 markdownify 将 HTML 转换为标准 Markdown 格式
"""

from __future__ import annotations

import copy
import json
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from html import escape as escape_html
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple
from urllib.parse import urljoin, urlsplit

markdownify = None
requests = None
BeautifulSoup = None


def _expand_user_path(text: str) -> str:
    """Expand a leading current-user ``~``, ``~/`` or Windows backslash tilde when home is known."""
    if text != "~" and not text.startswith("~/") and not (
        os.name == "nt" and text.startswith("~\\")
    ):
        return text
    if os.name != "nt" and os.environ.get("HOME") == "":
        return text
    home = os.path.expanduser("~")
    if not home or home == "~":
        return text
    if text == "~":
        return home
    rest = text[2:].lstrip("/\\") if os.name == "nt" else text[2:].lstrip("/")
    return os.path.join(home, rest) if rest else home


def _load_crawl_dependencies():
    """Import crawl libraries only when a crawl or conversion actually runs."""
    global markdownify, requests, BeautifulSoup
    if markdownify is not None and requests is not None and BeautifulSoup is not None:
        return
    try:
        import markdownify as markdownify_mod
        import requests as requests_mod
        from bs4 import BeautifulSoup as soup_cls
    except ImportError as exc:
        raise ImportError(
            "缺少爬取依赖 requests、beautifulsoup4 或 markdownify: %s" % exc
        )
    markdownify = markdownify_mod
    requests = requests_mod
    BeautifulSoup = soup_cls


try:
    _load_crawl_dependencies()
except ImportError:
    # --help and argument errors must still work before the crawl libraries exist.
    pass

BASE_URL = "https://help.aliyun.com"

# ANOLISA 文档 URL 列表
DOC_URLS = [
    ("releasenotes", "/zh/alinux/releasenotes"),
    ("agentic-os", "/zh/alinux/agentic-os"),
    ("getting-started", "/zh/alinux/agentic-os-getting-started"),
    ("cosh-usage", "/zh/alinux/how-to-use-alibaba-cloud-linux-4-agentic-edition"),
    ("configuration", "/zh/alinux/manage-configurations"),
    ("extensibility", "/zh/alinux/extensibility-for-skill-and-mcp"),
    ("agentsight", "/zh/alinux/how-to-use-agentsight"),
    ("agentseccore", "/zh/alinux/how-to-use-agentseccore"),
    ("tokenless", "/zh/alinux/how-to-use-tokenless"),
    ("ws-ckpt", "/zh/alinux/how-to-use-ws-ckpt"),
    ("deploy-openclaw", "/zh/alinux/deploy-openclaw-claude-code-in-one-step"),
    ("resize-ecs", "/zh/alinux/resize-ecs-online-in-one-sentence"),
    ("faq", "/zh/alinux/faq"),
]

def get_page_content(url, final_urls=None):
    """获取页面 HTML 内容，并在 final_urls 中记录跟随重定向后的地址"""
    _load_crawl_dependencies()
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        }
        response = requests.get(BASE_URL + url, headers=headers, timeout=30)
        response.raise_for_status()
        if final_urls is not None:
            final_urls[url] = response.url
        status_code = getattr(response, 'status_code', None)
        if (
            isinstance(status_code, int)
            and not isinstance(status_code, bool)
            # 206 carries only part of the page; saving it would replace a full copy.
            and (status_code == 206 or not (200 <= status_code < 300))
        ):
            raise requests.HTTPError(
                f"Unexpected HTTP status {status_code} for {BASE_URL + url}",
                response=response,
            )
        # Response.text silently replaces invalid bytes. Reject the page before
        # that lossy text can replace a usable cached copy.
        html = response.content.decode("utf-8")
        if not html.strip():
            print("  ❌ 获取失败: 响应内容为空")
            return None
        return html
    except Exception as e:
        print(f"  ❌ 获取失败: {e}")
        return None


_TRANSPARENT_INLINE_TAGS = frozenset({
    "abbr", "acronym", "bdi", "bdo", "big", "cite", "data", "dfn", "font",
    "ins", "label", "mark", "small", "span", "time", "tt", "u", "var", "wbr",
})
_INVISIBLE_MARKUP_NODES = frozenset({"Comment", "Doctype"})
_EMPHASIS_TAGS = frozenset({"b", "strong", "em", "i"})


def _is_transparent_container(node: Any) -> bool:
    """Return True when markdownify renders node as its children alone."""
    name = getattr(node, "name", None)
    if name in _TRANSPARENT_INLINE_TAGS:
        return True
    if name == "a":
        href = node.get("href")
        return not (isinstance(href, str) and href)
    return False


def _is_chomping_anchor(node: Any) -> bool:
    return getattr(node, "name", None) == "a" and _is_transparent_container(node)


def _trailing_in_anchor(node: Any) -> bool:
    """Whether node is trailing content of an href-less anchor (chomped)."""
    while node.next_sibling is None:
        node = node.parent
        if not _is_transparent_container(node):
            return False
        if _is_chomping_anchor(node):
            return True
    return False


def _leading_markdown_kind(node: Any, leading: bool = False) -> Optional[str]:
    """Classify how a node's Markdown starts: word, emphasis, other, or None.

    `leading` marks chomped href-less anchor start content."""
    if isinstance(node, str):
        if type(node).__name__ in _INVISIBLE_MARKUP_NODES:
            return None
        text = node.lstrip() if leading else node
        if not text:
            return None
        if not text.strip() and _trailing_in_anchor(node):
            return None
        if text[0].isspace():
            return "other"
        return "word" if text[0].isalnum() else "other"
    name = getattr(node, "name", None)
    if name is None:
        return None
    if name in _EMPHASIS_TAGS:
        if not node.get_text(strip=True) and node.find("img") is None:
            return None
        lead = re.match(r"[\t \r\n]+", node.get_text())
        if not leading and lead and "\n" not in lead.group(0) and "\r" not in lead.group(0):
            return "other"
        return "emphasis"
    if not _is_transparent_container(node):
        return "other"
    anchor = _is_chomping_anchor(node)
    for child in node.children:
        kind = _leading_markdown_kind(child, leading or anchor)
        if kind is not None:
            return kind
    return None


def _following_label_target(label: Any, body: Any) -> Tuple[Optional[str], Any]:
    """Return the kind and insertion node for content after label."""
    node = label
    following = label.next_sibling
    while True:
        while following is not None:
            kind = _leading_markdown_kind(following)
            if kind is not None:
                return kind, node
            following = following.next_sibling
        parent = node.parent
        if parent is None or parent is body or not _is_transparent_container(parent):
            return None, node
        node = parent
        following = parent.next_sibling


def _separate_bold_labels(body: Any) -> None:
    """Let CommonMark close bold warning labels before the following word.

    Out of scope: flattened/dropped tags (unknown, ruby-like, empty linked
    anchors, empty code) and symbol-leading text (emoji, ©).
    """
    for label in body.find_all(["b", "strong"]):
        if not label.get_text().endswith((":", "：")):
            continue
        if label.find_parent(["pre", "code", "kbd", "samp", re.compile(r"^h[1-6]$")]):
            continue
        kind, target = _following_label_target(label, body)
        if kind not in ("word", "emphasis"):
            continue
        target.insert_after(" ")


# Tags that markdownify renders as block-level elements.
_BLOCK_TAGS = frozenset((
    "article", "blockquote", "caption", "dd", "div", "dl", "dt",
    "figcaption", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li",
    "ol", "p", "pre", "section", "table", "ul",
))


_NON_TEXT_STRINGS = frozenset((
    "CData", "Comment", "Declaration", "Doctype", "ProcessingInstruction",
    "Script", "Stylesheet", "TemplateString",
))


def _is_text_node(node: Any) -> bool:
    """Return True for real text, excluding comments and doctypes."""
    return isinstance(node, str) and type(node).__name__ not in _NON_TEXT_STRINGS


def _video_renders_content(video: Any) -> bool:
    """Return True when markdownify renders a video tag as visible content."""
    if video.get("src") or video.get("poster"):
        return True
    for source in video.find_all("source"):
        if source.get("src") is not None:
            if source.get("src"):
                return True
            break
    return bool(video.get_text(strip=True) or video.find_all("img"))


def _renders_nothing(node: Any) -> bool:
    """Return True when a node produces no visible Markdown content."""
    if _is_text_node(node):
        return not node.strip()
    name = getattr(node, "name", None)
    if name is None:
        return True
    if name == "br":
        return True
    if name == "img":
        return False
    if name == "q":
        return False
    if name == "video":
        return not _video_renders_content(node)
    if name in ("sub", "sup") and node.get_text():
        return False
    if node.get_text(strip=True):
        return False
    return all(_renders_nothing(child) for child in node.children)


def _next_visible_sibling(tag: Any) -> Any:
    """Return the first sibling after tag that renders visible content.

    A list wrapped in inline markup (for example a CMS-generated
    <span>) has no sibling of its own before the parent item
    continues, so keep looking past such wrappers: the visible content
    after the wrapper is what follows the list. Block wrappers already
    separate their contents, so the search stops at them.
    """
    node = tag
    while node is not None:
        parent = getattr(node, "parent", None)
        if parent is None:
            return None
        siblings = list(parent.children)
        for index, child in enumerate(siblings):
            if child is not node:
                continue
            for sibling in siblings[index + 1:]:
                if _renders_nothing(sibling):
                    continue
                return sibling
            break
        if getattr(parent, "name", None) in _BLOCK_TAGS:
            return None
        node = parent
    return None


def _is_inline_node(node: Any) -> bool:
    """Return True when node is inline text or an inline element."""
    if node is None:
        return False
    if _is_text_node(node):
        return True
    return getattr(node, "name", None) not in _BLOCK_TAGS


def _separate_cell_paragraphs(body):
    """Keep adjacent paragraphs distinct without splitting a Markdown row."""
    for cell in body.find_all(["td", "th"]):
        previous_paragraph = False
        for child in list(cell.children):
            if isinstance(child, str) and not child.strip():
                continue
            if getattr(child, "name", None) != "p":
                previous_paragraph = False
                continue
            if not child.get_text(strip=True) and not any(
                img.get("src") for img in child.find_all("img")
            ):
                continue
            if previous_paragraph:
                # convert_br keeps real cell breaks distinct from literal text.
                child.insert_before(_tag_factory(cell).new_tag("br"))
            previous_paragraph = True


def _cell_span(cell, attribute, limit):
    """Read a bounded span from an HTML attribute, defaulting to one."""
    value = cell.get(attribute)
    if not isinstance(value, str):
        return 1
    value = value.strip(" \t\n\r\f")
    if value.startswith("-"):
        return 1
    if value.startswith("+"):
        value = value[1:]
    digits = re.match(r"[0-9]+", value)
    if digits is None:
        return 1
    # Clamp the text first: int() rejects very long digit strings.
    value = digits.group(0).lstrip("0") or "0"
    return limit if len(value) > len(str(limit)) else min(int(value), limit)


def _child_tags(tag, names):
    """Return the direct child elements of tag with one of the given names."""
    return [child for child in tag.children if getattr(child, "name", None) in names]


def _table_row_groups(table):
    """Yield the rows of each row group in a table, without nested tables."""
    rows = []
    for child in _child_tags(table, ("tr", "thead", "tbody", "tfoot")):
        if child.name == "tr":
            rows.append(child)
            continue
        if rows:
            yield rows
            rows = []
        yield _child_tags(child, ("tr",))
    if rows:
        yield rows


def _next_carried_column(carried, column):
    """Return the first carried column at or after `column`, or None."""
    starts = [start for start in carried if start >= column]
    return min(starts) if starts else None


def _has_tag_factory(candidate):
    """Return True if candidate defines a real new_tag() method."""
    if candidate is None:
        return False
    # Inspect class and instance attributes directly so bs4 < 4.15 Tag.__getattr__
    # cannot treat "new_tag" as a child-tag lookup returning None or a Tag.
    if callable(getattr(type(candidate), "new_tag", None)):
        return True
    inst_dict = getattr(candidate, "__dict__", None)
    return isinstance(inst_dict, dict) and callable(inst_dict.get("new_tag"))


def _tag_factory(node, soup=None):
    """Return the BeautifulSoup (or compatible) factory for creating new tags."""
    if _has_tag_factory(soup):
        return soup
    factory = None
    seen = set()
    current = node
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _has_tag_factory(current):
            factory = current
        current = getattr(current, "parent", None)
    if factory is not None:
        return factory
    raise TypeError(
        "Cannot create gap cell without a BeautifulSoup tag factory"
    )


def _insert_gap_cells(row, count, tag_name, before=None, soup=None):
    """Insert empty cells so later cells keep their column."""
    if count <= 0:
        return
    factory = _tag_factory(row, soup)
    for _ in range(count):
        gap = factory.new_tag(tag_name)
        if before is None:
            row.append(gap)
        else:
            before.insert_before(gap)


def _place_carried_cells(row, carried, column, before=None):
    """Insert carried rowspan clones at `column`, returning the next column."""
    while column in carried:
        _, cell, width = carried.pop(column)
        clone = copy.copy(cell)
        del clone["rowspan"]
        if before is None:
            row.append(clone)
        else:
            before.insert_before(clone)
        column += width
    return column


def _expand_row_spans(body, soup=None):
    """Repeat each cell that spans rows in every row it covers."""
    # Markdown tables have no rowspan. Without the copy, the next row starts
    # one column early and its cells sit under the wrong headers.
    # Inner tables go first, so copies of a cell that holds one are complete.
    factory = soup if _has_tag_factory(soup) else None
    for table in reversed(body.find_all("table")):
        for rows in _table_row_groups(table):
            pending = {}  # first column -> [rows below, cell, width]
            for index, row in enumerate(rows):
                started = dict(pending)
                carried = dict(pending)
                column = 0

                for cell in _child_tags(row, ("td", "th")):
                    column = _place_carried_cells(row, carried, column, cell)
                    width = max(1, _cell_span(cell, "colspan", 1000))
                    limit = _next_carried_column(carried, column)
                    if limit is not None and column + width > limit:
                        width = limit - column
                    # Hand the renderer the same bounded width used for
                    # layout. It would parse the original attribute again.
                    if cell.get("colspan") is not None:
                        cell["colspan"] = str(width)
                    # As in HTML, a span ends with its row group, and
                    # rowspan="0" reaches that end.
                    span = _cell_span(cell, "rowspan", 65534)
                    span = min(span or len(rows), len(rows) - index)
                    if span > 1:
                        pending[column] = [span - 1, cell, width]
                    column += width
                for start in sorted(carried):
                    if start < column:
                        continue
                    if start > column:
                        _insert_gap_cells(
                            row,
                            start - column,
                            carried[start][1].name,
                            soup=factory,
                        )
                        column = start
                    column = _place_carried_cells(row, carried, column)
                for start, entry in started.items():
                    entry[0] -= 1
                    if not entry[0] and pending.get(start) is entry:
                        del pending[start]


def _normalize_table_headers(body: Any, soup: Any) -> None:
    """Give each Markdown table one header spanning all visible columns."""
    for table in body.find_all("table"):
        groups = list(_table_row_groups(table))
        rows = [row for group in groups for row in group]
        if not rows:
            continue

        # GFM discards cells beyond the header width. Rowspan expansion has
        # already normalized each colspan and placed any carried cells.
        widths = [
            sum(int(cell.get("colspan", 1)) for cell in _child_tags(row, ("th", "td")))
            for row in rows
        ]
        _insert_gap_cells(rows[0], max(widths) - widths[0], "th", soup=soup)

        # markdownify infers a header from the first element of each group.
        # Keep metadata outside the rows and join groups only after resolving spans.
        if len(groups) > 1 or _child_tags(table, ("caption", "colgroup")):
            merged = soup.new_tag("tbody")
            merged.extend(rows)
            for section in _child_tags(table, ("thead", "tbody", "tfoot")):
                section.decompose()
            table.append(merged)


def _flatten_nested_tables(body: Any, soup: Any) -> None:
    """Keep nested rows readable inside the single parent Markdown cell."""
    for table in reversed(body.find_all("table")):
        parent = table.parent
        while parent is not None and parent.name not in ("td", "th"):
            parent = parent.parent
        if parent is None:
            continue
        rows = [
            _child_tags(row, ("td", "th"))
            for group in _table_row_groups(table)
            for row in group
        ]
        caption = table.find("caption", recursive=False)
        if caption is not None:
            rows.insert(0, [caption])
        inline = soup.new_tag("span")
        for row in rows:
            if not row:
                continue
            if inline.contents:
                inline.append(soup.new_tag("br"))
            for index, cell in enumerate(row):
                if index:
                    inline.append(" | ")
                for child in list(cell.contents):
                    inline.append(child.extract())
        if inline.contents:
            for side, insert in (
                ("previous_sibling", table.insert_before),
                ("next_sibling", table.insert_after),
            ):
                sibling = getattr(table, side)
                while isinstance(sibling, str) and not sibling.strip():
                    sibling.extract()
                    sibling = getattr(table, side)
                if sibling is not None and getattr(sibling, "name", None) != "br":
                    insert(soup.new_tag("br"))
        table.replace_with(inline)


def _replace_break(tag: Any, separator: str) -> None:
    # Older Beautiful Soup versions can attach content to a self-closing
    # break after an earlier bare <br>. Keep that content in the document.
    if getattr(tag, "contents", None):
        tag.insert_before(separator)
        tag.unwrap()
    else:
        tag.replace_with(separator)


def _use_newlines_in_code_blocks(body):
    """Replace br inside pre with the newline it displays as."""
    for pre in body.find_all("pre"):
        for line_break in pre.find_all("br"):
            # markdownify renders br as two spaces and a newline. In a code block
            # the spaces are literal and break a shell line ending in a backslash.
            _replace_break(line_break, "\n")


_INLINE_CODE_TAGS = ("code", "kbd", "samp")


def _normalize_inline_code(body: Any) -> None:
    """Join command fragments but keep separately marked keys distinct."""
    if body.find(_INLINE_CODE_TAGS) is None:
        return
    # Editors wrap keys and command fragments in spans, sometimes empty
    # ones. Unwrap inside out so the sibling walk sees the entire run.
    # Keep whitespace nodes in place as real separators.
    for span in reversed(body.find_all("span")):
        if all(
            getattr(child, "name", None) in _INLINE_CODE_TAGS + ("wbr",)
            or type(child).__name__ in _INVISIBLE_MARKUP_NODES
            or (_is_text_node(child) and not child.strip())
            for child in span.children
        ):
            span.unwrap()
    parents = [body]
    while parents:
        previous = None
        for child in list(parents.pop().children):
            # markdownify omits comments, so their neighbors still touch.
            if type(child).__name__ == "Comment":
                continue
            name = getattr(child, "name", None)
            if name in _INLINE_CODE_TAGS:
                if name == "code" and previous is not None and previous.name == "code":
                    previous.extend(list(child.children))
                    child.decompose()
                    continue
                # markdownify wraps all three in backticks. Touching delimiters
                # become literal backticks inside a single CommonMark span.
                if previous is not None:
                    child.insert_before(" ")
                previous = child
            elif name != "wbr":
                # An optional word break emits nothing. Text and <br> end the run.
                previous = None
                if name and name != "pre":
                    parents.append(child)


def _resolve_guide_url(base: str, target: str) -> str:
    """Resolve links without losing empty path segments or explicit queries."""
    parts = urlsplit(target)
    if parts.path and not parts.scheme and not target.startswith("/"):
        directory = urlsplit(base).path.rpartition("/")[0] + "/"
        if "//" in directory or "//" in parts.path:
            # urljoin filters empty segments when merging relative paths.
            # Use a rooted path so it still resolves dots. The leading dot
            # keeps a directory starting with // from becoming a host.
            target = "/." + directory + target
    resolved = urljoin(base, target)
    # A bare hash still selects the top of a page. Older urljoin versions
    # drop the delimiter along with the empty fragment.
    if target.endswith("#") and "#" not in resolved:
        resolved += "#"
    # A fragment inherits the base query. An explicit '?' clears it, even
    # when urljoin has copied a previous filter or dropped the delimiter.
    source = base if target.startswith("#") else target
    _, delimiter, query = source.partition("#")[0].partition("?")
    if not delimiter or query:
        return resolved

    page, _, fragment = resolved.partition("#")
    return page.partition("?")[0] + "?" + ("#" + fragment if "#" in target else "")


def _link_base(soup, page_url):
    """Return the URL that relative targets in the served document refer to."""
    # As in browsers, only the first base with an href counts, even if unusable.
    hrefs = [tag.get("href") for tag in soup.find_all("base")]
    href = next((href for href in hrefs if href is not None), "")
    try:
        base = _resolve_guide_url(page_url, href.strip())
    except ValueError:
        return page_url
    return base if base.startswith(("http://", "https://")) else page_url


def _mark_task_items(body: Any) -> None:
    """Convert a leading checkbox when its list item has an inline label."""
    def non_comment_children(tag: Any) -> Iterator[Any]:
        # A stripped BeautifulSoup comment becomes ordinary, visible text.
        return (child for child in tag.children if type(child).__name__ != "Comment")

    def first_child(tag: Any) -> Any:
        return next(
            (
                child for child in non_comment_children(tag)
                if not isinstance(child, str) or child.strip()
            ),
            None,
        )

    def caption_siblings(node: Any) -> Iterator[Any]:
        # An inline wrapper may contain only the checkbox. Continue after
        # that wrapper, but never cross a paragraph or list item boundary.
        while True:
            parent = node.parent
            siblings = non_comment_children(parent)
            for sibling in siblings:
                if sibling is node:
                    break
            yield from siblings
            if parent.name not in ("label", "span"):
                return
            node = parent

    def enclosing_item(control: Any) -> Any:
        parent = control.parent
        while parent is not None and parent.name != "li":
            parent = parent.parent
        return parent

    for item in body.find_all("li"):
        control = first_child(item)
        while getattr(control, "name", None) in ("p", "label", "span"):
            control = first_child(control)
        if (
            getattr(control, "name", None) != "input"
            or str(control.get("type", "")).lower() != "checkbox"
            or sum(enclosing_item(node) is item for node in item.find_all("input")) != 1
        ):
            continue

        # Keep the marker with its inline label. An empty control paragraph
        # must not produce a marker on its own line before a later paragraph.
        prefix = []
        label = None
        for sibling in caption_siblings(control):
            name = getattr(sibling, "name", None)
            if name in ("span", "label") and _renders_nothing(sibling):
                continue
            if name == "br" or (
                isinstance(sibling, str) and not sibling.strip()
            ):
                prefix.append(sibling)
                continue
            if (
                isinstance(sibling, str)
                or name in _INLINE_CODE_TAGS
                or name in _EMPHASIS_TAGS
                or name in ("a", "img", "label", "span", "s", "del")
            ):
                label = sibling
            break
        if label is None:
            continue
        for sibling in prefix:
            if isinstance(sibling, str):
                sibling.replace_with("")
            else:
                sibling.decompose()
        if isinstance(label, str):
            label.replace_with(label.lstrip())
        control.replace_with("[x] " if "checked" in control.attrs else "[ ] ")


def _plain_title_line(text: str, *, strip_site_suffix: bool = False) -> str:
    """Collapse title whitespace without interpreting inline punctuation."""
    line = re.sub(r"\s+", " ", text)
    if strip_site_suffix:
        # Split before trimming so a suffix-only <title> has an empty prefix.
        # The same spaced hyphen in an authored <h1> belongs to the title.
        line = line.partition(" - ")[0]
    return line.strip()


def _extract_document_title(soup: Any, article: Any) -> str:
    """Prefer the saved article's heading over a page-wide banner."""
    for heading in article.find_all("h1") + soup.find_all("h1"):
        # A heading is one line in the cache. Only explicit breaks need a
        # separator. Inline tags can split a word across several text nodes.
        for br in heading.find_all("br"):
            _replace_break(br, " ")
        title = _plain_title_line(heading.get_text())
        if title:
            return title

    title_tag = soup.find('title')
    if title_tag is not None:
        title = _plain_title_line(title_tag.get_text(), strip_site_suffix=True)
        if title:
            return title

    return "未知标题"


def _escape_literal_references(text: str) -> str:
    """Protect already decoded character references from Markdown's second pass."""
    return re.sub(r"&(?=[A-Za-z0-9#]+;)", "&amp;", text)


def extract_markdown(html, url, final_url=None):
    """使用 markdownify 提取并转换为 Markdown 格式"""
    _load_crawl_dependencies()
    if not isinstance(html, str) or not html.strip():
        print("  ❌ 页面内容为空")
        return None

    # html.parser preserves source CRLF in preformatted text. Normalize before
    # parsing so Windows text output cannot turn one break into CR CR LF.
    html = html.replace("\r\n", "\n").replace("\r", "\n")
    soup = BeautifulSoup(html, 'html.parser')

    # Hidden previews and templates can contain a complete article skeleton.
    # Keep searchable until-found sections. Remove children before parents.
    for tag in reversed(soup.find_all()):
        hidden = tag.get("hidden")
        if tag.name == "template" or (
            hidden is not None and hidden.lower() != "until-found"
        ):
            tag.decompose()

    # 提取 meta 信息
    meta_modified = soup.find('meta', {'name': 'last-modified'})
    last_mod = meta_modified.get('content', '') if meta_modified else ''

    # 找到 markdown-body 容器
    markdown_body = soup.find('div', class_='markdown-body')

    if not markdown_body:
        print("  ⚠️ 未找到 markdown-body 容器")
        # 尝试其他容器
        for cls in ['doc-content', 'article-content', 'content']:
            markdown_body = soup.find('div', class_=cls)
            if markdown_body:
                break

    if not markdown_body:
        print("  ❌ 未找到有效文档内容容器")
        return None

    # 清理不需要的元素
    for tag in markdown_body.find_all(['script', 'style', 'nav', 'footer', 'header']):
        tag.decompose()

    title = _extract_document_title(soup, markdown_body)

    # Icon-only anchors otherwise lose both their name and destination.
    # Insert plain text before the empty-page check and normal label escaping.
    for anchor in markdown_body.find_all("a"):
        label = (anchor.get("aria-label") or "").strip()
        if (
            label
            and (anchor.get("href") or "").strip()
            and not anchor.get_text(strip=True)
            and anchor.find(["img", "video"]) is None
            and not any(
                (node.get("aria-hidden") or "").strip().lower() == "true"
                for node in (anchor, *anchor.parents)
            )
        ):
            anchor.string = " ".join(label.split())

    # A playable video without a poster or fallback produces an empty
    # link. Keep source elements intact and escape the name as ordinary
    # fallback text during conversion.
    for video in markdown_body.find_all("video"):
        label = " ".join((video.get("aria-label") or "").split())
        if (
            not label
            or video.get("poster")
            or video.get_text(strip=True)
            or video.find("img")
        ):
            continue
        source = video.find("source", attrs={"src": True})
        target = video.get("src") or (source.get("src") if source else "")
        if target.strip() and not any(
            (node.get("aria-hidden") or "").strip().lower() == "true"
            for node in (video, *video.parents)
        ):
            video.append(label)

    # Separators and breaks can produce nonempty Markdown even when the
    # response contains no instructions. Keep an existing cache in that case.
    if not markdown_body.get_text(strip=True) and not any(
        (tag.get(attribute) or "").strip()
        for element, attribute in (("img", "src"), ("video", "poster"))
        for tag in markdown_body.find_all(element)
    ):
        print("  ❌ 提取的文档内容为空")
        return None

    # Cached Markdown no longer has the source page's URL context.
    link_base = _link_base(soup, final_url or BASE_URL + url)
    # markdownify also emits links from a video or its first source and
    # uses the poster as the linked image.
    for element, attribute in (
        ("a", "href"),
        ("img", "src"),
        ("video", "src"),
        ("video", "poster"),
        ("source", "src"),
    ):
        for tag in markdown_body.find_all(element):
            if element == "source" and tag.parent.name != "video":
                continue
            alt = tag.get("alt") if element == "img" else None
            if isinstance(alt, str):
                # Normalize before either markdownify conversion path.
                tag["alt"] = _normalize_image_alt(alt)
            link_title = tag.get("title")
            if element in ("a", "img") and isinstance(link_title, str):
                tag["title"] = _escape_literal_references(
                    _sanitize_link_title(link_title)
                )
            target = tag.get(attribute)
            if not isinstance(target, str):
                continue
            target = target.strip()
            if not target:
                continue
            try:
                resolved = _resolve_guide_url(link_base, target)
                resolved = resolved.replace(" ", "%20").replace("\\", "%5C")
            except ValueError:
                # Keep malformed source targets rather than aborting the page.
                continue
            # HTML parsing already decoded the attribute. A literal &copy;
            # in the URL must survive Markdown's own entity decoding.
            resolved = _escape_literal_references(resolved)
            # In Markdown's <...> form, parentheses are literal even when unpaired.
            # Encode angle brackets so they cannot terminate the destination early.
            if "(" in resolved or ")" in resolved:
                resolved = f"<{resolved.replace('<', '%3C').replace('>', '%3E')}>"
            tag[attribute] = resolved

    # Markdown has no disclosure widget. Preserve both block boundaries so
    # the summary, instructions and next alternative cannot become one line.
    for panel in markdown_body.find_all("details"):
        panel.name = "div"
        for label in panel.find_all("summary", recursive=False):
            label.name = "p"

    _separate_bold_labels(markdown_body)
    _expand_row_spans(markdown_body, soup)
    _separate_cell_paragraphs(markdown_body)
    _flatten_nested_tables(markdown_body, soup)
    _normalize_table_headers(markdown_body, soup)
    _use_newlines_in_code_blocks(markdown_body)
    _mark_task_items(markdown_body)

    _normalize_inline_code(markdown_body)

    # Join bare text such as <span>~</span>~~ before escaping block markers.
    # Stop at real formatting, links, code and nested blocks.
    for item in markdown_body.find_all(["li", "blockquote"]):
        if not re.search(r"[\[~=#>+-]|[0-9][.)]", item.get_text()):
            continue
        pending = list(item.children)
        while pending:
            child = pending.pop()
            if type(child).__name__ in _INVISIBLE_MARKUP_NODES:
                child.extract()
            elif getattr(child, "name", None) in _TRANSPARENT_INLINE_TAGS:
                pending.extend(child.children)
                child.unwrap()

    # 使用 markdownify 转换
    # heading_style='ATX' 使用 # 标题格式
    # bullets='- 使用 - 作为无序列表
    content = _convert_guide(str(markdown_body))

    # 后处理：优化格式
    content = post_process_markdown(content)
    if not isinstance(content, str) or not content.strip():
        print("  ❌ 提取的文档内容为空")
        return None

    return {
        "url": url,
        "full_url": BASE_URL + url,
        "title": title,
        "last_modified": last_mod,
        "content": content,
    }


def _normalize_image_alt(text: str) -> str:
    """Keep a decoded HTML attribute literal inside a Markdown image label."""
    # Blank lines split the image (and any enclosing link) into paragraphs.
    # A Markdown renderer would also parse <PATH> and decode &copy; again.
    single_line = re.sub(r"[\r\n][ \r\n\t]*", " ", text)
    return escape_html(single_line, quote=False)


def _escape_label(text: str) -> str:
    """Quote literal label delimiters and backslashes outside code spans."""
    return re.sub(r"([\\\[\]`])", r"\\\1", text)


def _escape_reference_definitions(text: str) -> str:
    """Protect literal [key]: lines without turning authored links into text."""
    if "]:" not in text:
        return text
    spans = iter(_protected_inline_spans(text))
    span = next(spans, None)

    def escape(match: re.Match) -> str:
        nonlocal span
        close = match.end(2) - 1
        # A bracket in a generated link label can be escaped or part of code.
        if _trailing_backslashes(text, close) % 2:
            return match.group(0)
        for pos in (match.start(2), close):
            while span is not None and span[1] <= pos:
                span = next(spans, None)
            if span is not None and span[0] <= pos:
                return match.group(0)
        return match.group(1) + "\\" + match.group(2) + ":"

    return re.sub(r"(?m)^([ \t]*)(\[[^\[\]\n]+\]):", escape, text)


def _code_fence(text: str) -> str:
    """Use at least three backticks and outgrow every run in the example."""
    if "```" not in text:
        return "```"
    return "`" * (1 + max(map(len, re.findall(r"`+", text))))


def _table_code_line(line: str) -> str:
    if not line:
        return ""
    fence = _code_fence(line)
    # CommonMark removes one space on each side, except in all-space spans.
    padding = " " if line.strip(" ") else ""
    return f"{fence}{padding}{line}{padding}{fence}"


def _fence_language(pre: Any) -> str:
    """Prefer the code's language, falling back to the guide's pre class."""
    # Table cells flatten newlines, so a fence label would become literal code.
    if pre.find_parent(["td", "th"]):
        return ""
    for tag in (pre.find("code"), pre):
        if tag is None:
            continue
        for name in tag.get("class", []):
            if re.fullmatch(r"language-[\w.+#-]+", name):
                return name[len("language-"):]
    return ""
def _sanitize_link_title(title: str) -> str:
    """Keep control characters and backslashes in a link title from breaking Markdown."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", title).replace("\\", "\\\\")


def _html_int_attribute(tag: Any, attribute: str) -> Optional[int]:
    """Return a signed ASCII integer attribute, or None for invalid values."""
    if not tag.has_attr(attribute):
        return None
    value = tag.get(attribute)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not re.fullmatch(r"[+-]?[0-9]+", text):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _ordered_item_numbers(parent: Any) -> Dict[int, int]:
    """Number the direct children of one <ol>, including empty reset items."""
    items = parent.find_all("li", recursive=False)
    reversed_list = parent.has_attr("reversed")
    number = _html_int_attribute(parent, "start")
    if number is None:
        number = len(items) if reversed_list else 1
    # BeautifulSoup compares tags by contents. Equal siblings need distinct numbers.
    numbers = {}
    for item in items:
        value = _html_int_attribute(item, "value")
        if value is not None:
            number = value
        numbers[id(item)] = number
        number += -1 if reversed_list else 1
    return numbers


def _convert_guide(html: str) -> str:
    """Preserve table markup and choose code fences before HTML boundaries are lost."""
    _load_crawl_dependencies()
    options = dict(
        heading_style="ATX", bullets="-", strip=["script", "style"],
        table_infer_header=True, code_language_callback=_fence_language,
    )
    # markdownify checks only the immediate parent for inline images.
    # Use the ancestor-aware converter for headings with wrapped diagrams.
    options["keep_inline_images_in"] = ["a"]
    heading_images = "<img" in html and re.search(r"<h[1-6]\b", html)
    table_markup = "<table" in html and ("<img" in html or "<br" in html or "|" in html)
    ordered_markup = (
        re.search(
            r"<ol\b[^>]*[\s](?:start|reversed)\b|<li\b[^>]*[\s]value\s*=",
            html,
            re.IGNORECASE,
        )
        is not None
    )
    has_labels = ("<a " in html or "<img" in html) and any(c in html for c in "[]\\`")
    # Ignore angle brackets in attributes such as wrapped link targets.
    has_label_angles = "<a " in html and re.search(r">[^<>]*&lt;", html)
    has_link_punctuation = "!" in html and ("<a " in html or "<video" in html)
    has_emphasis_in_alt = "<img" in html and re.search(
        r"""<img\b[^>]*\balt=(?:"[^"]*[*_]|'[^']*[*_]|[^\s"'>]*[*_])""", html
    )
    has_scripts = "<sup" in html or "<sub" in html
    has_lists = "<ul" in html or "<ol" in html
    # The fast path sees HTML entities, while escape() sees decoded text.
    # In <your region>, CommonMark treats the second word as an HTML attribute.
    word = r"[A-Za-z][A-Za-z0-9-]*"
    placeholder = rf"/?{word}(?:[ \t\r\n]+{word})*"
    # Decoded comments, declarations and tags with attributes can disappear
    # as raw HTML. Keep URL and email autolinks outside this prefix match.
    markup = rf"(?:[!?]|/?{word}(?=[ \t\r\n/]|&gt;|>))"
    has_placeholders = re.search(rf"&lt;{markup}", html)
    if (
        "\\" not in html
        and "<video" not in html
        and "<blockquote" not in html
        and "<pre" not in html
        and not ("<p" in html and re.search(r">\s*[~=]", html))
        and "<code" not in html
        and "<kbd" not in html and "<samp" not in html and not heading_images
        and not has_labels and not has_label_angles and not has_link_punctuation
        and not table_markup and not has_scripts
        and not has_lists and not ordered_markup and not has_placeholders
        and not re.search(r"&amp;[A-Za-z0-9#]+;", html)
        and "`" not in html and not has_emphasis_in_alt
        and not (
            "<p" in html and re.search(r">\s*(?:[#+-]|\[|&gt;|[0-9]{1,9}[.)])", html)
        )
    ):
        return markdownify.markdownify(html, **options)

    def escape_placeholders(prose: str) -> str:
        # CommonMark reads a literal <instance-id> as a tag.
        return re.sub(rf"<(?={markup})", "&lt;", prose)

    # The parsed tags stay alive for this conversion only.
    ordered_numbers: Dict[int, int] = {}

    class GuideConverter(markdownify.MarkdownConverter):

        def process_text(self, el: Any, parent_tags: Any = None) -> str:
            # Quoted arguments can contain significant repeated spaces.
            if (
                parent_tags
                and "pre" not in parent_tags
                and any(tag in parent_tags for tag in _INLINE_CODE_TAGS)
            ):
                parent_tags = parent_tags | {"pre"}
            text = super().process_text(el, parent_tags)
            # Protect bare prose before markdownify adds nested list
            # bullets, quote prefixes, rules and code fences.
            if parent_tags and el.parent.name in ("li", "blockquote"):
                text = self._escape_block_markers(text, parent_tags)
            if not has_link_punctuation or not text.endswith("!"):
                return text
            if parent_tags and ("_noformat" in parent_tags or "a" in parent_tags):
                return text
            # A literal ! can turn the following [label](url) into an image.
            # Protect it before the converter adds real image markers.
            following = _next_visible_sibling(el)
            name = getattr(following, "name", None)
            if name in ("a", "video") or (
                (_is_transparent_container(following) or name == "picture")
                and following.find(["a", "video"]) is not None
            ):
                # escape() already protected the authored backslashes.
                return text[:-1] + r"\!"
            return text

        def convert_p(self, el: Any, text: str, parent_tags: Any) -> str:
            paragraph = super().convert_p(el, text, parent_tags)
            return self._escape_block_markers(paragraph, parent_tags)

        @staticmethod
        def _escape_block_markers(paragraph: str, parent_tags: Any) -> str:
            if "_inline" in parent_tags:
                return paragraph
            # Escape paragraph text before real block markers are added.
            paragraph = _escape_reference_definitions(paragraph)
            # For numbered steps only the delimiter can be escaped.
            paragraph = re.sub(
                r"(?m)^([ \t]*[0-9]{1,9})([.)])(?=[ \t]|$)", r"\1\\\2", paragraph
            )
            # Literal tildes can start a fence that consumes the rest of
            # the page. Dashes and equals signs can turn text into a
            # Setext heading, even after an explicit line break.
            return re.sub(
                r"(?m)^([ \t]*)(~{3,}|=+(?=[ \t]*$)|-(?=[- \t]*$)"
                r"|>|(?:#{1,6}|[+-])(?=[ \t]|$))",
                r"\1\\\2", paragraph,
            )

        def convert_a(self, el: Any, text: str, parent_tags: Any) -> str:
            link = super().convert_a(el, text, parent_tags)
            if "]:" in text and any(
                "]:" in text[start:end]
                for start, end in _protected_inline_spans(text, protect_targets=False)
            ):
                # CommonMark tries block definitions before inline code. A
                # space inside the target is legal for a link but prevents
                # the apparent destination in [`a]: b`](url) from swallowing it.
                prefix = f"[{text.strip()}]("
                return link.replace(prefix, prefix + " ", 1)
            return link

        def convert_hN(self, n: int, el: Any, text: str, parent_tags: Any) -> str:
            if "_inline" in parent_tags or el.find(_INLINE_CODE_TAGS) is None:
                return super().convert_hN(n, el, text, parent_tags)
            # markdownify collapses whitespace again across the whole heading.
            # Keep ATX headings on one line and let _normalize_heading clean prose.
            hashes = "#" * max(1, min(6, n))
            title = text.strip().replace("\n", " ")
            return f"\n\n{hashes} {title}\n\n"

        def convert_li(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            parent = el.parent
            if parent is None or parent.name != "ol":
                return super().convert_li(el, text, *args, **kwargs)
            text = (text or "").strip()
            if not text:
                return "\n"
            if id(el) not in ordered_numbers:
                ordered_numbers.update(_ordered_item_numbers(parent))
            bullet = f"{ordered_numbers[id(el)]}. "
            bullet_width = len(bullet)
            bullet_indent = " " * bullet_width
            text = re.sub(
                r"^(.*)",
                lambda match: bullet_indent + match.group(1) if match.group(1) else "",
                text,
                flags=re.MULTILINE,
            )
            text = bullet + text[bullet_width:]
            return f"{text}\n"

        def escape(self, text: str, parent_tags: Any) -> str:
            # markdownify skips escape() for code. Protect authored text
            # before adding our own entities for literal placeholders.
            text = _escape_literal_references(text)
            escape = super().escape
            if "a" in parent_tags or "video" in parent_tags:
                # Video fallback text becomes a link or poster label too.
                # Keep literal addresses from becoming nested autolinks.
                return _transform_inline_prose(
                    text,
                    lambda part: escape(
                        _escape_label(part.replace("<", "&lt;")), parent_tags
                    ),
                    protect_targets=False,
                )

            def literal_prose(part: str) -> str:
                # Protect authored backslashes before adding Markdown escapes.
                part = part.replace("\\", "\\\\")
                prose = escape(escape_placeholders(part), parent_tags)
                return prose.replace("`", r"\`")

            # Preserve code-form arguments such as `<ID>` without treating
            # unrelated backticks in the same text node as code delimiters.
            if "<" not in text or "`" not in text:
                return literal_prose(text)
            pieces = []
            cursor = 0
            for start, end in _protected_inline_spans(text, protect_targets=False):
                span = text[start:end]
                if not re.fullmatch(rf"`+<{placeholder}>`+", span):
                    continue
                pieces.append(literal_prose(text[cursor:start]))
                pieces.append(span)
                cursor = end
            pieces.append(literal_prose(text[cursor:]))
            return "".join(pieces)

        def convert_br(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            # A physical newline would split the row. Use the same inline
            # break as adjacent cell paragraphs, except in literal code.
            if el.find_parent(["td", "th"]) and not el.find_parent(
                ["code", "pre", "kbd", "samp"]
            ):
                return "<br>"
            return super().convert_br(el, text, *args, **kwargs)

        def convert_sup(self, el: Any, text: str, parent_tags: Any) -> str:
            # Flattening an exponent can change a documented quantity.
            if not text or "pre" in parent_tags or "code" in parent_tags:
                return text
            return f"<{el.name}>{text}</{el.name}>"

        convert_sub = convert_sup

        def convert_pre(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            if el.find_parent(["td", "th"]):
                # Cell rendering flattens newlines. Protect each line before
                # markdownify can trim an escaped space from a command.
                lines = text.strip("\n").split("\n")
                spans = "<br>".join(_table_code_line(line) for line in lines)
                # Separate neighboring backtick runs even for an empty block.
                return f"\n\n{spans}\n\n"
            if not text:
                return super().convert_pre(el, text, *args, **kwargs)
            fence = _code_fence(text)
            language = _fence_language(el)
            # Only add the newline needed to put the closing fence on its own line.
            body = text if text.endswith("\n") else text + "\n"
            return f"\n\n{fence}{language}\n{body}{fence}\n\n"

        def convert_code(self, el: Any, text: str, parent_tags: Any) -> str:
            # markdownify chomps edge spaces out of inline spans, dropping
            # an escaped trailing space from a copied command. Pad the span
            # so CommonMark trims the padding, not the command.
            if "_noformat" in parent_tags or "\n" in text or text == text.strip():
                return super().convert_code(el, text, parent_tags)
            fence = "`" * (
                1 + max((len(run) for run in re.findall(r"`+", text)), default=0)
            )
            padding = " " if text.strip() else ""
            return f"{fence}{padding}{text}{padding}{fence}"

        convert_kbd = convert_code
        convert_samp = convert_code

        def convert_video(self, el: Any, text: str, parent_tags: Any) -> str:
            # Inline mode normally drops both the playable link and its poster.
            if "_inline" in parent_tags and el.find_parent(
                ["th", "td", "h1", "h2", "h3", "h4", "h5", "h6"]
            ):
                parent_tags = parent_tags - {"_inline"}
            return super().convert_video(el, text, parent_tags)

        def convert_img(self, el: Any, text: str, parent_tags: Any) -> str:
            # Attribute text cannot contain authored HTML code or emphasis.
            if el.get("alt"):
                el["alt"] = re.sub(r"([\\\[\]`*_])", r"\\\1", el["alt"])
            # Inline mode keeps only alt text, losing image-only links as well.
            # A link or paragraph may separate the image from the table cell.
            if el.get("src") and el.find_parent(["td", "th"]):
                image = super().convert_img(el, text, set())
                # A pipe in the newly retained URL or title must not split the row.
                return image.replace("|", r"\|")
            if el.get("src") and parent_tags.intersection({"h1", "h2", "h3", "h4", "h5", "h6"}):
                return super().convert_img(el, text, set())
            return super().convert_img(el, text, parent_tags)

        def convert_list(self, el: Any, text: str, parent_tags: Any) -> str:
            if parent_tags.intersection({"td", "th"}):
                # The cell converter flattens physical newlines. Preserve
                # item boundaries without inserting HTML into code spans.
                steps = _transform_inline_prose(
                    text.strip(), lambda part: re.sub(r"\n\s*", "<br>", part)
                )
                return f"\n{steps}\n" if steps else ""
            # A nested list ends with a bare newline, so inline siblings after
            # it would otherwise continue the last nested item.
            result = super().convert_list(el, text, parent_tags)
            if "li" in parent_tags and _is_inline_node(_next_visible_sibling(el)):
                return result + "\n\n" if result.strip() else "\n\n"
            return result

        convert_ul = convert_list
        convert_ol = convert_list

        def convert_td(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            return super().convert_td(el, _escape_cell_pipes(text), *args, **kwargs)

        def convert_th(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            return super().convert_th(el, _escape_cell_pipes(text), *args, **kwargs)

    return GuideConverter(**options).convert(html)


def _escape_cell_pipes(text: str) -> str:
    """Escape bare pipes inside a table cell so GFM does not split the row.

    GFM treats "|" as a cell separator even inside a code span, so text such
    as `/mode approval [recommend|auto|trust]` added extra cells and shifted
    the whole table. Inside code every input backslash is literal. Give
    the table parser its own escape so it cannot consume one from the code.
    """
    if "|" not in text:
        return text
    parts = []
    cursor = 0
    for start, end in _protected_inline_spans(text):
        if text[start] != "`":  # Link targets use the normal escaping rules.
            continue
        parts.append(_escape_prose_pipes(text[cursor:start]))
        parts.append(text[start:end].replace("|", r"\|"))
        cursor = end
    parts.append(_escape_prose_pipes(text[cursor:]))
    return "".join(parts)


def _escape_prose_pipes(text: str) -> str:
    """Keep existing escapes such as those added by convert_img."""
    pieces = []
    for index, character in enumerate(text):
        if character == "|" and _trailing_backslashes(text, index) % 2 == 0:
            pieces.append("\\|")
        else:
            pieces.append(character)
    return "".join(pieces)


def _trailing_backslashes(text: str, end: int) -> int:
    """Count consecutive backslashes immediately preceding `end` in `text`."""
    cursor = end
    while cursor > 0 and text[cursor - 1] == '\\':
        cursor -= 1
    return end - cursor


def _post_process_prose(segment, re_mod):
    """Apply Markdown prose cleanup outside fenced code blocks."""
    # 3. 清理多余的空行（连续超过3个）
    while '\n\n\n\n' in segment:
        segment = segment.replace('\n\n\n\n', '\n\n\n')

    # Only an ordered list starting at 1 can interrupt a paragraph.
    segment = re_mod.sub(r'\n\n(- |\* |1\. )', r'\n\1', segment)

    # 5. 修复 Markdown 链接文本末尾多余空格（不改普通方括号或行内代码）
    spans = iter(_protected_inline_spans(segment))
    span = next(spans, None)

    def _clean_links(match):
        nonlocal span
        for position in (match.start(), match.start(2), match.end(2) - 1):
            while span is not None and span[1] <= position:
                span = next(spans, None)
            if span is not None and span[0] <= position:
                return match.group(0)
        # Skip escaped literal brackets (`\[... ](url)`) and labels ending in
        # an unescaped backslash (`[foo\ ](url)`), where removing the space
        # would turn `\` + `]` into an escaped `\]` and break the link.
        if (
            _trailing_backslashes(segment, match.start()) % 2 == 1
            or _trailing_backslashes(segment, match.end(1)) % 2 == 1
        ):
            return match.group(0)
        return f"[{match.group(1)}]("

    segment = re_mod.sub(r'\[([^\]]*?[^\s\]])(\s+)\]\(', _clean_links, segment)
    return segment


_ATX_HEADING_LINE_RE = re.compile(r'^ {0,3}#{1,6}(?:[ \t\r]|$)')
_BLOCK_START_LINE_RE = re.compile(
    r'^(?:'
    r' {0,3}#{1,6}(?:[ \t\r]|$)'
    r'|[ \t]*[-*+][ \t]'
    r'|[ \t]*\d+[.)][ \t]'
    r'|[ \t]*>'
    r'| {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|=+[ \t]*)\r?$'
    r')'
)


def _is_inline_code_boundary(text: str, newline_pos: int) -> bool:
    """Return True if the newline at `newline_pos` terminates an inline code span."""
    prev_start = text.rfind('\n', 0, newline_pos) + 1
    prev_line = text[prev_start:newline_pos]
    if not prev_line.strip() or _ATX_HEADING_LINE_RE.match(prev_line):
        return True

    next_end = text.find('\n', newline_pos + 1)
    next_line = text[newline_pos + 1:] if next_end == -1 else text[newline_pos + 1:next_end]
    if not next_line.strip() or _BLOCK_START_LINE_RE.match(next_line):
        return True
    return False


def _protected_inline_spans(
    text: str, *, protect_targets: bool = True
) -> Iterator[Tuple[int, int]]:
    """Protect inline code and, for assembled Markdown, link targets."""
    runs = list(re.finditer(r'`+|\n', text))
    next_run = {}
    code_ends = {}
    # Index matching runs once so unmatched openers do not rescan the paragraph;
    # inline code spans may cross soft line breaks (CommonMark §6.1) until a
    # blank line or block-level boundary terminates the enclosing block.
    for run in reversed(runs):
        if run.group() == '\n':
            if next_run and _is_inline_code_boundary(text, run.start()):
                next_run.clear()
            continue
        length = run.end() - run.start()
        if length in next_run:
            code_ends[run.start()] = next_run[length]
        # When an odd backslash run escapes the first backtick of a multi-tick
        # run, the forward scanner skips `\` + `` ` `` and lands on
        # `run.start() + 1` as a length-(N - 1) opener. Keep `next_run[length]`
        # intact so backslashes remain literal inside already-open code spans
        # (CommonMark §6.1).
        if (
            length > 1
            and _trailing_backslashes(text, run.start()) % 2 == 1
            and (length - 1) in next_run
        ):
            code_ends[run.start() + 1] = next_run[length - 1]
        next_run[length] = run.end()

    cursor = 0
    label_depth = 0
    while cursor < len(text):
        character = text[cursor]
        if character == '\\':
            cursor += 2
            continue
        if character == '`':
            start = cursor
            while cursor < len(text) and text[cursor] == '`':
                cursor += 1
            if start in code_ends:
                # Backslashes inside code are literal, including before its closer.
                cursor = code_ends[start]
                yield start, cursor
            continue
        if protect_targets and character == "[":
            label_depth += 1
        elif character == ']' and label_depth:
            label_depth -= 1
            if text[cursor + 1:cursor + 2] == '(':
                target_end = _link_target_end(text, cursor + 2)
                if target_end is not None:
                    yield cursor + 1, target_end
                    cursor = target_end
                    continue
        cursor += 1


def _link_target_end(text: str, start: int) -> Optional[int]:
    """Skip a link destination and optional title, where backticks are literal."""
    cursor = start
    depth = 1
    quote = ''
    in_angle = False
    while cursor < len(text) and text[cursor] != '\n':
        character = text[cursor]
        if character == '\\':
            cursor += 2
            continue
        if quote:
            if character == quote:
                quote = ''
        elif in_angle:
            if character == '>':
                in_angle = False
        elif character in ('"', "'") and (
            cursor == start or text[cursor - 1].isspace()
        ):
            quote = character
        elif character == '<' and (cursor == start or text[cursor - 1].isspace()):
            in_angle = True
        elif character == '(':
            depth += 1
        elif character == ')':
            depth -= 1
            if depth == 0:
                return cursor + 1
        cursor += 1
    return None


def _transform_inline_prose(
    text: str, transform: Callable[[str], str], *, protect_targets: bool = True
) -> str:
    """Apply cleanup only to text outside protected spans."""
    parts = []
    cursor = 0
    for start, end in _protected_inline_spans(text, protect_targets=protect_targets):
        parts.append(transform(text[cursor:start]))
        parts.append(text[start:end])
        cursor = end
    parts.append(transform(text[cursor:]))
    return ''.join(parts)


def _escape_closing_hashes(heading: str) -> str:
    """Keep space-separated final hashes visible in an ATX heading."""
    return re.sub(r" (#+)$", r" \\\1", heading)


def _normalize_heading(title: str) -> str:
    """Clean heading prose without rewriting inline code or link targets."""
    return _transform_inline_prose(
        title, lambda prose: re.sub(r'\s+', ' ', prose.replace('**', ''))
    ).strip()


def _continue_containers(line: str, prefixes: list) -> Tuple[str, list]:
    """Strip active quote markers and list indents up to the first dedent."""
    for depth, width in enumerate(prefixes):
        if width is None:
            quote = re.match(r' {0,3}> ?', line)
            if not quote:
                return line, prefixes[:depth]
            line = line[quote.end():]
        elif line.startswith(' ' * width):
            line = line[width:]
        elif line.strip():
            return line, prefixes[:depth]
        else:
            # A blank line between blocks need not carry the list indent.
            line = ''
    return line, prefixes


def _start_containers(line: str, prefixes: list) -> str:
    """Record new containers before testing the relative fence indentation."""
    while True:
        quote = re.match(r' {0,3}> ?', line)
        if quote:
            prefixes.append(None)
            line = line[quote.end():]
            continue
        item = re.match(r' {0,3}(?:[-*+]|\d{1,9}[.)])( +)', line)
        if not item:
            return line
        # Include the marker's leading indent. Five or more spaces after a
        # marker start indented code, so only one is list padding.
        width = item.end() if len(item[1]) <= 4 else item.start(1) + 1
        prefixes.append(width)
        line = line[width:]


def post_process_markdown(content):
    """Markdown 后处理：优化格式（跳过围栏代码块内部）"""

    lines = content.split('\n')
    segments = []
    prose_buf = []
    fence_buf = []
    fence = ''
    prefixes = []

    for line in lines:
        view, active = _continue_containers(line, prefixes)
        if fence and active != prefixes:
            # The enclosing item or quote ended without an explicit closer.
            segments.append((True, '\n'.join(fence_buf)))
            fence_buf = []
            fence = ''
        prefixes = active
        if not fence:
            view = _start_containers(view, prefixes)

        marker = re.match(r' {0,3}(`{3,}|~{3,})(.*)', view)
        if fence:
            fence_buf.append(line)
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                segments.append((True, '\n'.join(fence_buf)))
                fence_buf = []
                fence = ''
            continue

        if marker:
            # A backtick fence cannot have backticks in its info string.
            if marker[1][0] == "`" and "`" in marker[2]:
                prose_buf.append(line)
                continue
            if prose_buf:
                segments.append((False, '\n'.join(prose_buf)))
                prose_buf = []
            fence = marker[1]
            fence_buf.append(line)
            continue

        # 1. 清理标题中的多余加粗标记（保留完整标题文本）
        if re.match(r'^#{1,6} ', line):
            level = re.match(r'^#{1,6}', line).group()
            title_content = _normalize_heading(line[len(level):])
            line = f"{level} {title_content}"
        # The container-relative view also finds headings in quotes and lists.
        if re.match(r"^ {0,3}#{1,6}[ \t]+\S", view):
            line = _escape_closing_hashes(line)
        prose_buf.append(line)

    if prose_buf:
        segments.append((False, '\n'.join(prose_buf)))
    if fence_buf:
        segments.append((True, '\n'.join(fence_buf)))

    output = [
        text if is_fenced else _post_process_prose(text, re)
        for is_fenced, text in segments
    ]
    return '\n'.join(output)

def _write_text_atomic(output_path, content):
    """原子写入文本文件，避免中断时破坏已有缓存"""
    output_path = Path(output_path)
    try:
        lstat_res = output_path.lstat()
    except OSError:
        mode = 0o644
    else:
        if stat.S_ISLNK(lstat_res.st_mode):
            raise OSError(f"Refusing to write through symlink: {output_path}")
        mode = stat.S_IMODE(lstat_res.st_mode)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.",
        suffix=".tmp",
        dir=output_path.parent,
    )
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
        try:
            os.chmod(tmp_name, mode)
        except OSError:
            pass
        os.replace(tmp_name, output_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _local_crawl_time() -> datetime:
    """Start from UTC to distinguish both occurrences of a repeated local hour."""
    return datetime.now(timezone.utc).astimezone()


def _escape_heading_literal(text: str) -> str:
    """Keep decoded page text literal through Markdown's inline parser."""
    # HTML parsing has already decoded the title. Protect both <PATH> and
    # literal entity spellings such as &copy; from a second interpretation.
    escaped = escape_html(text, quote=False)
    # Quote backslashes, brackets and backticks before adding escapes for
    # emphasis and strikethrough. The body's heading cleanup drops literal **.
    return re.sub(r"([*_~])", r"\\\1", _escape_label(escaped))


def _format_cache_heading(title: object) -> str:
    """Serialize one ATX heading without changing the plain summary title."""
    line = _plain_title_line(title) if isinstance(title, str) else ""
    if not line:
        raise ValueError("Markdown title is empty")

    heading = "# " + _escape_heading_literal(line)
    return _escape_closing_hashes(heading)


def save_markdown_file(data, output_path):
    """保存为 Markdown 文件"""
    if not data or not isinstance(data.get('content'), str) or not data['content'].strip():
        raise ValueError("Markdown content is empty")
    heading = _format_cache_heading(data.get("title"))

    crawl_time = _local_crawl_time().isoformat(timespec="seconds")
    
    # 构建文件内容
    file_content = f"""{heading}

> **爬取时间**: {crawl_time}
> **原文链接**: {data['full_url']}
> **文档更新**: {data['last_modified']}

---

{data['content']}
"""
    
    _write_text_atomic(output_path, file_content)
    
    return file_content

def crawl_all_docs(reference_dir):
    """爬取所有文档"""
    reference_dir = Path(reference_dir)
    print("=" * 60)
    print("ANOLISA 文档爬取 (Markdownify v2)")
    print(f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)
    
    results = []
    success_count = 0
    final_urls = {}
    
    for filename, url in DOC_URLS:
        print(f"\n[{filename}] {url}")
        
        # 获取页面
        html = get_page_content(url, final_urls)
        if not html:
            results.append({
                'filename': filename,
                'url': url,
                'status': 'failed',
                'error': '获取页面失败'
            })
            continue
        
        # 提取 Markdown
        try:
            data = extract_markdown(html, url, final_urls.get(url))
        except (ValueError, RecursionError) as exc:
            # Malformed lists or deeply nested HTML can fail inside the
            # converter. Keep the old page and report the rest of the batch.
            reason = f"Cannot convert {filename}.md: {type(exc).__name__}"
            print(reason, file=sys.stderr)
            results.append({
                'filename': filename,
                'url': url,
                'status': 'failed',
                'error': reason,
            })
            continue
        if not data or not isinstance(data.get('content'), str) or not data['content'].strip():
            results.append({
                'filename': filename,
                'url': url,
                'status': 'failed',
                'error': '提取文档内容为空'
            })
            continue
        
        # 保存文件
        output_path = reference_dir / f"{filename}.md"
        try:
            save_markdown_file(data, output_path)
        except (OSError, ValueError) as exc:
            reason = f"Cannot save {output_path.name}: {getattr(exc, 'strerror', None) or str(exc)}"
            print(reason, file=sys.stderr)
            results.append({
                'filename': filename,
                'url': url,
                'status': 'failed',
                'error': reason,
            })
            continue
        
        print(f"  ✓ 已保存: {output_path}")
        print(f"  ✓ 内容长度: {len(data['content'])} 字符")
        
        results.append({
            'filename': filename,
            'url': url,
            'status': 'success',
            'title': data['title'],
            'content_length': len(data['content']),
            'last_modified': data['last_modified'],
            'crawl_time': _local_crawl_time().isoformat()
        })
        
        success_count += 1
        time.sleep(0.5)  # 避免请求过快
    
    # 生成摘要
    summary = {
        'crawl_time': _local_crawl_time().isoformat(),
        'total_docs': len(DOC_URLS),
        'success_count': success_count,
        'failed_count': len(DOC_URLS) - success_count,
        'results': results
    }
    
    summary_path = reference_dir / 'crawl_summary.json'
    try:
        _write_text_atomic(summary_path, json.dumps(summary, ensure_ascii=False, indent=2))
    except OSError as exc:
        reason = f"Cannot save {summary_path.name}: {exc.strerror or type(exc).__name__}"
        print(reason, file=sys.stderr)
        summary['summary_error'] = reason
    
    print("\n" + "=" * 60)
    print(f"爬取完成！成功: {success_count}/{len(DOC_URLS)}")
    if 'summary_error' not in summary:
        print(f"摘要已保存: {summary_path}")
    print("=" * 60)
    
    return summary

_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or a Windows NTFS directory junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            return False
        return False
    if os.name == "nt":
        try:
            return getattr(os.lstat(path), "st_reparse_tag", 0) == _JUNCTION_REPARSE_TAG
        except OSError:
            return False
    return False


def _has_symlink_component(path: Path, stop_at: Optional[Path] = None) -> bool:
    """Return True if path or any managed ancestor below stop_at is a link or junction."""
    candidate = path
    while True:
        if stop_at is not None and candidate == stop_at:
            return False
        try:
            if _is_link_or_junction(candidate):
                return True
        except OSError:
            return True
        parent = candidate.parent
        if parent == candidate:
            return False
        if stop_at is None and candidate.name == ".cache":
            return False
        candidate = parent


def _can_write_or_create_dir(path: Path, stop_at: Optional[Path] = None) -> bool:
    """Return True if path is a writable dir or can be created under a writable ancestor."""
    if (stop_at is not None or ".cache" in path.parts) and _has_symlink_component(path, stop_at=stop_at):
        return False
    candidate = path
    while True:
        try:
            is_link = _is_link_or_junction(candidate)
            exists = candidate.exists()
        except OSError:
            return False
        if is_link:
            return False
        if exists:
            try:
                return candidate.is_dir() and os.access(candidate, os.W_OK)
            except OSError:
                return False
        parent = candidate.parent
        if parent == candidate:
            return False
        candidate = parent


def _resolve_default_output_dir(
    cache_dir: Optional[Path] = None,
    static_dir: Optional[Path] = None,
    script_dir: Optional[Path] = None,
) -> Path:
    """Select the default output directory, preferring a writable/creatable user cache."""
    cache_stop_at: Optional[Path] = None
    if cache_dir is None:
        cache_stop_at = Path(os.path.abspath(Path.home()))
        cache_dir = cache_stop_at / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
    if static_dir is None:
        static_dir = Path("/usr/share/anolisa/skills/anolisa-guide/reference")
        static_stop_at: Optional[Path] = Path("/usr")
    else:
        static_stop_at = static_dir.parent
    if script_dir is None:
        script_dir = Path(os.path.abspath(Path(__file__).parent))

    # 优先使用用户缓存目录（已存在且可写，或可从最近已存在的可写祖先目录创建）
    if _can_write_or_create_dir(cache_dir, stop_at=cache_stop_at):
        return cache_dir
    if (
        not _has_symlink_component(static_dir, stop_at=static_stop_at)
        and static_dir.is_dir()
        and os.access(static_dir, os.W_OK)
    ):
        # 缓存目录不可写，尝试静态目录（开发环境）
        return static_dir
    # 使用相对路径（开发环境）
    return script_dir.parent / 'reference'


OUTPUT_LOCK_TIMEOUT = 420.0


def _has_control_or_invalid_utf8(value: str) -> bool:
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value):
        return True
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _load_dir_lock_helpers():
    import importlib.util
    setup_path = Path(__file__).resolve().parent / "setup_env.py"
    spec = importlib.util.spec_from_file_location("setup_env", setup_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载目录锁辅助模块: {setup_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.acquire_dir_lock, mod.release_dir_lock, mod.inherited_dir_lock_matches


def main(argv=None):
    """主函数"""
    import argparse
    
    parser = argparse.ArgumentParser(description='ANOLISA 文档爬取脚本')
    parser.add_argument('--output-dir', type=str, help='指定输出目录（默认使用用户缓存目录）')
    args = parser.parse_args(argv)

    # 确定输出目录
    if args.output_dir is not None:
        if not args.output_dir.strip() or _has_control_or_invalid_utf8(args.output_dir):
            print("错误: --output-dir 不能为空、纯空白或包含控制字符/非法 UTF-8", file=sys.stderr)
            return 1
    try:
        _load_crawl_dependencies()
    except ImportError as exc:
        print("错误: %s" % exc, file=sys.stderr)
        return 1
    if args.output_dir is not None:
        # 用户指定输出目录
        reference_dir = Path(_expand_user_path(args.output_dir))
    else:
        reference_dir = _resolve_default_output_dir()
    
    # 加载目录锁辅助函数，避免 setup_env.py 缺失、不可读或损坏时抛出未捕获回溯
    try:
        acquire_dir_lock, release_dir_lock, inherited_matches = _load_dir_lock_helpers()
    except (OSError, ImportError, AttributeError, SyntaxError, RuntimeError) as e:
        print(f"错误: 无法加载目录锁辅助模块: {e}", file=sys.stderr)
        return 1
    # 确保 reference 目录存在并获取目录锁
    lock_fd = None
    owns_lock = False
    try:
        reference_dir.mkdir(parents=True, exist_ok=True)
        reference_dir = Path(os.path.abspath(os.fspath(reference_dir)))
        if not inherited_matches(reference_dir):
            lock_fd, _ = acquire_dir_lock(reference_dir, timeout=OUTPUT_LOCK_TIMEOUT)
            if lock_fd is None:
                print(f"错误: 输出目录正被其他爬取进程占用: {reference_dir}", file=sys.stderr)
                return 1
            if 0 <= lock_fd <= 2:
                # A closed stdio descriptor lets os.open() hand out fd 0/1/2.
                import fcntl

                new_fd = fcntl.fcntl(lock_fd, fcntl.F_DUPFD, 3)
                os.close(lock_fd)
                lock_fd = new_fd
            owns_lock = True
    except OSError as e:
        print(f"错误: 无法锁定输出目录 {reference_dir}: {e}", file=sys.stderr)
        return 1
    try:
        print(f"输出目录: {reference_dir}")
        summary = crawl_all_docs(reference_dir)
    finally:
        if owns_lock:
            release_dir_lock(lock_fd)
    if summary['failed_count'] > 0:
        print(
            f"错误: {summary['failed_count']}/{summary['total_docs']} 篇文档爬取失败",
            file=sys.stderr,
        )
        for result in summary.get('results') or []:
            if isinstance(result, dict) and result.get('status') == 'failed':
                print(
                    f"  - {result.get('filename', '?')}: {result.get('error', '未知错误')}",
                    file=sys.stderr,
                )
        return 1
    if summary.get('summary_error'):
        return 1
    return 0


def _report_stdout_failure(what, error):
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        if devnull != target:
            try:
                os.dup2(devnull, target)
            finally:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def _run_cli(argv=None):
    """Run main() and report closed or failed stdout writes with status 1."""
    code = 0
    try:
        code = main(argv) or 0
    except BrokenPipeError as error:
        return _report_stdout_failure("guide crawl progress", error)
    except SystemExit as error:
        if isinstance(error.code, str):
            sys.stderr.write(error.code + "\n")
            code = 1
        elif error.code not in (None, 0):
            code = error.code if isinstance(error.code, int) else 1
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("guide crawl progress", error)
    return code


if __name__ == '__main__':
    # A redirected GBK stream cannot encode the progress icons. Escaping
    # those characters keeps the pipe readable by check_docs.py.
    if getattr(sys.stdout, "errors", None) == "strict" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(_run_cli())
