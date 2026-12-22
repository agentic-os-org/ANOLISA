#!/usr/bin/env python3
"""
ANOLISA 文档爬取脚本
使用 markdownify 将 HTML 转换为标准 Markdown 格式
"""
import copy
import ipaddress
import json
import os
import re
import socket
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import markdownify
import requests
from bs4 import BeautifulSoup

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

MAX_REDIRECTS = 5


def _sanitize_redirect_for_log(target_url: str) -> str:
    """Format a redirect URL for diagnostics without exposing userinfo, zones, or queries."""
    if not isinstance(target_url, str) or re.search(r"[\x00-\x1f\x7f]", target_url):
        return "<invalid redirect target>"
    try:
        parts = urlsplit(target_url)
        if not parts.scheme:
            return "<redirect target>"
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return "<redacted redirect target>"
        if "%" in parts.hostname:
            return "<redacted redirect target>"
        host_raw = parts.hostname
        host = f"[{host_raw}]" if ":" in host_raw else host_raw
        port = f":{parts.port}" if parts.port is not None else ""
        return f"{parts.scheme}://{host}{port}{parts.path}"
    except ValueError:
        return "<invalid redirect target>"


def _validate_redirect_target(target_url: str) -> None:
    """Allow only HTTPS redirects resolving to global (public) IP addresses."""
    if not isinstance(target_url, str) or re.search(r"[\x00-\x1f\x7f]", target_url):
        raise ValueError("Unsafe redirect target (invalid or contains control characters)")
    safe_target = _sanitize_redirect_for_log(target_url)
    try:
        parts = urlsplit(target_url)
        host = parts.hostname
        port = parts.port or 443
    except ValueError:
        raise ValueError("Unsafe redirect target (malformed URL or port)") from None
    if parts.scheme.lower() != "https" or not host:
        raise ValueError(f"Refusing non-HTTPS redirect target: {safe_target}")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"Refusing redirect target with credentials: {safe_target}")
    if "%" in host:
        raise ValueError(f"Refusing redirect target with zone identifier: {safe_target}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise ValueError(f"Redirect target resolution failed: {safe_target}") from None
        addresses = [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]
        if not addresses:
            raise ValueError(f"Redirect target resolved to no addresses: {safe_target}")
    else:
        addresses = [ip]
    for addr in addresses:
        addr = getattr(addr, "ipv4_mapped", None) or addr
        if not addr.is_global:
            safe_addr = str(addr).split("%", 1)[0]
            raise ValueError(f"Refusing redirect to non-public address {safe_addr}: {safe_target}")


def get_page_content(url, final_urls=None):
    """获取页面 HTML 内容，并在 final_urls 中记录校验后的重定向目标地址"""
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        }
        current_url = BASE_URL + url
        response = None
        for hop in range(MAX_REDIRECTS + 1):
            response = requests.get(
                current_url, headers=headers, timeout=30, allow_redirects=False
            )
            status_code = getattr(response, 'status_code', None)
            if (
                isinstance(status_code, int)
                and not isinstance(status_code, bool)
                and status_code in (301, 302, 303, 307, 308)
            ):
                if hop >= MAX_REDIRECTS:
                    raise ValueError(f"Too many redirects for {BASE_URL + url}")
                resp_headers = getattr(response, 'headers', None) or {}
                location = resp_headers.get('Location') or resp_headers.get('location')
                if not location:
                    raise ValueError(
                        f"Redirect HTTP {status_code} missing Location header for "
                        f"{_sanitize_redirect_for_log(current_url)}"
                    )
                try:
                    next_url = urljoin(current_url, location)
                except ValueError:
                    raise ValueError("Unsafe redirect target (malformed URL)") from None
                _validate_redirect_target(next_url)
                current_url = next_url
                continue
            break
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
                # A real HTML br is flattened by markdownify in inline mode.
                # A text node leaves a literal break in the Markdown cell.
                child.insert_before("<br>")
            previous_paragraph = True


def _cell_span(cell, attribute, limit):
    """Return a span as markdownify reads colspan: ASCII digits, else 1."""
    value = cell.get(attribute)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        return 1
    # Clamp the text first: int() rejects very long digit strings.
    value = value.lstrip("0") or "0"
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


def _expand_row_spans(body):
    """Repeat each cell that spans rows in every row it covers."""
    # Markdown tables have no rowspan. Without the copy, the next row starts
    # one column early and its cells sit under the wrong headers.
    # Inner tables go first, so copies of a cell that holds one are complete.
    for table in reversed(body.find_all("table")):
        for rows in _table_row_groups(table):
            pending = {}  # first column -> [rows below, cell, width]
            for index, row in enumerate(rows):
                started = dict(pending)
                carried = dict(pending)
                column = 0

                def fill(before):
                    nonlocal column
                    while column in carried:
                        _, cell, width = carried.pop(column)
                        clone = copy.copy(cell)
                        del clone["rowspan"]
                        if before is None:
                            row.append(clone)
                        else:
                            before.insert_before(clone)
                        column += width

                for cell in _child_tags(row, ("td", "th")):
                    fill(cell)
                    width = max(1, _cell_span(cell, "colspan", 1000))
                    # As in HTML, a span ends with its row group, and
                    # rowspan="0" reaches that end.
                    span = _cell_span(cell, "rowspan", 65534)
                    span = min(span or len(rows), len(rows) - index)
                    if span > 1:
                        pending[column] = [span - 1, cell, width]
                    column += width
                for start in sorted(carried):
                    if start >= column:
                        column = start
                        fill(None)
                for start, entry in started.items():
                    entry[0] -= 1
                    if not entry[0] and pending.get(start) is entry:
                        del pending[start]


def _use_newlines_in_code_blocks(body):
    """Replace br inside pre with the newline it displays as."""
    for pre in body.find_all("pre"):
        for line_break in pre.find_all("br"):
            # markdownify renders br as two spaces and a newline. In a code block
            # the spaces are literal and break a shell line ending in a backslash.
            line_break.replace_with("\n")


def _link_base(soup, page_url):
    """Return the URL that relative targets in the served document refer to."""
    # As in browsers, only the first base with an href counts, even if unusable.
    hrefs = [tag.get("href") for tag in soup.find_all("base")]
    href = next((href for href in hrefs if href is not None), "")
    try:
        base = urljoin(page_url, href.strip())
    except ValueError:
        return page_url
    return base if base.startswith(("http://", "https://")) else page_url


def extract_markdown(html, url, final_url=None):
    """使用 markdownify 提取并转换为 Markdown 格式"""
    if not isinstance(html, str) or not html.strip():
        print("  ❌ 页面内容为空")
        return None

    # html.parser preserves source CRLF in preformatted text. Normalize before
    # parsing so Windows text output cannot turn one break into CR CR LF.
    html = html.replace("\r\n", "\n").replace("\r", "\n")
    soup = BeautifulSoup(html, 'html.parser')

    # 提取标题
    title_tag = soup.find('h1')
    if not title_tag:
        title_tag = soup.find('title')
    title = title_tag.get_text(strip=True) if title_tag else "未知标题"
    # 清理标题中的网页后缀
    if ' - ' in title:
        title = title.split(' - ')[0]
    if 'Alibaba Cloud Linux' in title:
        title = title.replace(' - Alibaba Cloud Linux(Alinux)-阿里云帮助中心', '').strip()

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

    # Cached Markdown no longer has the source page's URL context.
    link_base = _link_base(soup, final_url or BASE_URL + url)
    for element, attribute in (("a", "href"), ("img", "src")):
        for tag in markdown_body.find_all(element):
            target = tag.get(attribute)
            if not isinstance(target, str):
                continue
            target = target.strip()
            if not target:
                continue
            try:
                resolved = urljoin(link_base, target).replace(" ", "%20")
            except ValueError:
                # Keep malformed source targets rather than aborting the page.
                continue
            # In Markdown's <...> form, parentheses are literal even when unpaired.
            # Encode angle brackets so they cannot terminate the destination early.
            if "(" in resolved or ")" in resolved:
                resolved = f"<{resolved.replace('<', '%3C').replace('>', '%3E')}>"
            tag[attribute] = resolved

    _expand_row_spans(markdown_body)
    _separate_cell_paragraphs(markdown_body)
    _use_newlines_in_code_blocks(markdown_body)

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


def _convert_guide(html: str) -> str:
    """Preserve table markup and choose code fences before HTML boundaries are lost."""
    options = dict(heading_style="ATX", bullets="-", strip=["script", "style"], table_infer_header=True)
    table_markup = "<table" in html and ("<img" in html or "<br" in html)
    if "<pre" not in html and not table_markup:
        return markdownify.markdownify(html, **options)

    class GuideConverter(markdownify.MarkdownConverter):
        def convert_br(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            # A physical newline would split the row. Use the same inline
            # break as adjacent cell paragraphs, except in literal code.
            if el.find_parent(["td", "th"]) and not el.find_parent(
                ["code", "pre", "kbd", "samp"]
            ):
                return "<br>"
            return super().convert_br(el, text, *args, **kwargs)

        def convert_pre(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            if "```" not in text:
                return super().convert_pre(el, text, *args, **kwargs)
            fence = "`" * (1 + max(map(len, re.findall(r"`+", text))))
            language = ""
            code = el.find("code")
            for name in code.get("class", []) if code else []:
                if re.fullmatch(r"language-[\w.+#-]+", name):
                    language = name[len("language-"):]
                    break
            body = text.strip("\n")
            return f"\n\n{fence}{language}\n{body}\n{fence}\n\n"

        def convert_img(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            # Inline mode keeps only alt text, losing image-only links as well.
            # A link or paragraph may separate the image from the table cell.
            if el.get("src") and el.find_parent(["td", "th"]):
                image = super().convert_img(el, text, set())
                # A pipe in the newly retained URL or title must not split the row.
                return image.replace("|", r"\|")
            return super().convert_img(el, text, *args, **kwargs)

    return GuideConverter(**options).convert(html)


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


def _protected_inline_spans(text: str) -> Iterator[Tuple[int, int]]:
    """Protect inline code and link targets from prose cleanup."""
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
        if character == '[':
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


def _transform_inline_prose(text: str, transform: Callable[[str], str]) -> str:
    """Apply cleanup only to text outside inline code and link targets."""
    parts = []
    cursor = 0
    for start, end in _protected_inline_spans(text):
        parts.append(transform(text[cursor:start]))
        parts.append(text[start:end])
        cursor = end
    parts.append(transform(text[cursor:]))
    return ''.join(parts)


def _normalize_heading(title: str) -> str:
    """Clean heading prose without rewriting inline code or link targets."""
    return _transform_inline_prose(
        title, lambda prose: re.sub(r'\s+', ' ', prose.replace('**', ''))
    ).strip()


def post_process_markdown(content):
    """Markdown 后处理：优化格式（跳过围栏代码块内部）"""

    lines = content.split('\n')
    segments = []
    prose_buf = []
    fence_buf = []
    in_fence = False
    fence_char = ''
    fence_len = 0

    for line in lines:
        leading_spaces = len(line) - len(line.lstrip(' '))
        stripped = line[leading_spaces:]
        fence_match = re.match(r'^(`{3,}|~{3,})', stripped) if leading_spaces <= 3 else None
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                # A backtick fence cannot have backticks in its info string.
                if marker[0] == "`" and "`" in stripped[len(marker):]:
                    prose_buf.append(line)
                    continue
                if prose_buf:
                    segments.append((False, '\n'.join(prose_buf)))
                    prose_buf = []
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_buf.append(line)
                continue
            if (
                marker[0] == fence_char
                and len(marker) >= fence_len
                and not stripped[len(marker):].strip()
            ):
                fence_buf.append(line)
                segments.append((True, '\n'.join(fence_buf)))
                fence_buf = []
                in_fence = False
                fence_char = ''
                fence_len = 0
                continue
        if in_fence:
            fence_buf.append(line)
            continue

        # 1. 清理标题中的多余加粗标记（保留完整标题文本）
        if re.match(r'^#{1,6} ', line):
            level = re.match(r'^#{1,6}', line).group()
            title_content = _normalize_heading(line[len(level):])
            prose_buf.append(f"{level} {title_content}")
        else:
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

def save_markdown_file(data, output_path):
    """保存为 Markdown 文件"""
    if not data or not isinstance(data.get('content'), str) or not data['content'].strip():
        raise ValueError("Markdown content is empty")

    # Keep the offset: hosts and containers in other zones may read this cache.
    # Starting from UTC also keeps a repeated daylight-saving hour unambiguous.
    crawl_time = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    
    # 构建文件内容
    file_content = f"""# {data['title']}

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
        except OSError as exc:
            reason = f"Cannot save {output_path.name}: {exc.strerror or type(exc).__name__}"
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
            'crawl_time': datetime.now().isoformat()
        })
        
        success_count += 1
        time.sleep(0.5)  # 避免请求过快
    
    # 生成摘要
    summary = {
        'crawl_time': datetime.now().isoformat(),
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

def _has_symlink_component(path: Path, stop_at: Optional[Path] = None) -> bool:
    """Return True if path or any managed ancestor below stop_at is a symlink."""
    candidate = path
    while True:
        if stop_at is not None and candidate == stop_at:
            return False
        try:
            if candidate.is_symlink():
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
            is_link = candidate.is_symlink()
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
        if not args.output_dir.strip() or "\x00" in args.output_dir:
            print("错误: --output-dir 不能为空、纯空白或包含 NUL 字符", file=sys.stderr)
            return 1
        # 用户指定输出目录
        reference_dir = Path(args.output_dir)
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
        return 1
    if summary.get('summary_error'):
        return 1
    return 0

if __name__ == '__main__':
    # A redirected GBK stream cannot encode the progress icons. Escaping
    # those characters keeps the pipe readable by check_docs.py.
    if getattr(sys.stdout, "errors", None) == "strict" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
