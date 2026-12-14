#!/bin/bash

set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-}"
HERMES_SKILLS_DIR="${HERMES_SKILLS_DIR:-${HERMES_HOME%/}/skills}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
PLUGIN_DST="${HERMES_HOME%/}/plugins/ws-ckpt"
SKILL_DST="${HERMES_SKILLS_DIR%/}/ws-ckpt"

if [ -z "$HERMES_BIN" ]; then
    HERMES_BIN="$(command -v hermes 2>/dev/null || true)"
fi

HERMES_CONFIG="${HERMES_CONFIG_PATH:-${HERMES_HOME%/}/config.yaml}"

if [ "$DRY_RUN" = "1" ]; then
    if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
        echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} timeout --kill-after=5s 30s $HERMES_BIN plugins disable ws-ckpt"
        echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} $HERMES_BIN plugins remove ws-ckpt"
    else
        echo "DRY-RUN: hermes CLI not found; skip CLI disable/remove"
    fi
    echo "DRY-RUN: update $HERMES_CONFIG to remove ws-ckpt entries"
    echo "DRY-RUN: rm -rf $PLUGIN_DST"
    echo "DRY-RUN: rm -rf $SKILL_DST"
    exit 0
fi

if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
    # A stalled gateway reload must not prevent local cleanup.
    HERMES_HOME="${HERMES_HOME%/}" timeout --kill-after=5s 30s "$HERMES_BIN" plugins disable ws-ckpt 2>/dev/null || {
        echo "Warning: hermes plugins disable failed or timed out; continuing local cleanup. Restart the Hermes gateway if needed." >&2
    }
fi

# 1. Remove ws-ckpt config from ~/.hermes/config.yaml before deleting files so
# any config cleanup failure aborts cleanly instead of leaving stale config.
if [ -f "$HERMES_CONFIG" ]; then
    config_rc=0
    python3 - "$HERMES_CONFIG" <<'PYEOF' || config_rc=$?
import errno
import math
import os
import re
import stat
import sys
import tempfile

PLUGINS_ANY_KEY_RE = re.compile(
    r"""^(?:plugins|"plugins"|'plugins')[ \t]*:(?:([ \t]+)(.*)|[ \t]*)$"""
)
ENABLED_KEY_RE = re.compile(
    r"""^([ \t]*)(enabled|"enabled"|'enabled')[ \t]*:(?:([ \t]+.*)|[ \t]*)$"""
)
WS_CKPT_KEY_RE = re.compile(
    r"""^[ \t]*(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')[ \t]*:(?:([ \t]+)(.*)|[ \t]*)$"""
)
ENABLED_ITEM_RE = re.compile(
    r"""^[ \t]*-[ \t]+(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')[ \t]*(?:#.*)?$"""
)
ENABLED_DECORATED_WS_CKPT_RE = re.compile(
    r"""^[ \t]*-[ \t]+(?:&[^\s,\[\]{}]+[ \t]+|!(?:<[^>]+>|[^\s,\[\]{}]*)[ \t]+)+(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')[ \t]*(?:#.*)?$"""
)
BLOCK_SCALAR_RE = re.compile(
    r"""^[|>](?:([+-])?([1-9])|([1-9])?([+-])?)(?:[ \t]+#.*|[ \t]*)$"""
)
DOC_MARKER_RE = re.compile(r"""^(?:---|\.\.\.)(?:[ \t]|$)""")
ANCHOR_PROP_RE = re.compile(r"""^&([^\s,\[\]{}:]+)(?=[ \t]|$)""")
TAG_PROP_RE = re.compile(r"""^!(?:<[^>]+>|[^\s,\[\]{}]*)(?=[ \t]|$)""")
ANCHOR_NAME_RE = re.compile(r"""[^\s,\[\]{}:]+""")
TAG_TOKEN_RE = re.compile(r"""!(?:<[^>]+>|[^\s,\[\]{}]*)""")
CONSERVATIVE_ANCHOR_RE = re.compile(r"""(?:^|[\s,\[\{:?\-])&([^\s,\[\]{}:]+)""")
CONSERVATIVE_ALIAS_RE = re.compile(r"""(?:^|[\s,\[\{:?\-])\*([^\s,\[\]{}:]+)""")
WS_CKPT_WORD_RE = re.compile(r"""(?:^|[\s,\[\{:,'"])ws-ckpt(?:$|[\s,\[\}\]:,'"])""")


class CleanupError(Exception):
    """Raised when config.yaml cannot be cleaned safely."""


def _split_eol(line):
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _unquote_flow_item(token):
    s = token.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _strip_node_properties(text):
    """Strip leading YAML &anchor and !tag properties, returning (anchors, rest)."""
    anchors = []
    rest = text.lstrip(" \t")
    while rest:
        am = ANCHOR_PROP_RE.match(rest)
        if am:
            anchors.append(am.group(1))
            rest = rest[am.end():].lstrip(" \t")
            continue
        tm = TAG_PROP_RE.match(rest)
        if tm:
            rest = rest[tm.end():].lstrip(" \t")
            continue
        break
    return anchors, rest


def _scan_quoted_scalar(text, quote, start=0):
    """Advance through a single- or double-quoted scalar.

    Returns ("closed", end_index) if the closing quote is found (where
    end_index is the index immediately after the closing quote), or
    ("open", len(text)) if the scalar continues onto subsequent lines.
    """
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                return "closed", i + 1
        else:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                return "closed", i + 1
        i += 1
    return "open", n


def _is_valid_trailing_after_node(trailing):
    stripped = trailing.strip()
    return stripped == "" or stripped.startswith("#")


def _scan_flow_fragment(text, stack, quote, expect_token):
    """Scan one line fragment of a YAML flow collection ({...} or [...]).

    Returns (status, stack, quote, expect_token) where status is:
      - "closed": outermost flow collection closed with only optional comment trailing
      - "open": still inside flow collection (stack non-empty)
      - "invalid": mismatched brackets or unexpected trailing tokens
    """
    stack = list(stack)
    after_json_key = False
    i = 0
    n = len(text)
    while i < n:
        if quote:
            q_status, next_i = _scan_quoted_scalar(text, quote, i)
            if q_status == "open":
                return "open", stack, quote, False
            quote = ""
            expect_token = False
            after_json_key = True
            i = next_i
            continue

        ch = text[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in (" ", "\t")):
            break

        if expect_token:
            after_json_key = False
            if ch == "&":
                am = ANCHOR_NAME_RE.match(text, i + 1)
                if am:
                    i = am.end()
                    continue
            if ch == "*":
                am = ANCHOR_NAME_RE.match(text, i + 1)
                if am:
                    i = am.end()
                    expect_token = False
                    after_json_key = True
                    continue
            if ch == "!":
                tm = TAG_TOKEN_RE.match(text, i)
                if tm:
                    i = tm.end()
                    continue
            if ch in ("'", '"'):
                quote = ch
                i += 1
                continue
            if ch == "{":
                stack.append("}")
                expect_token = True
                i += 1
                continue
            if ch == "[":
                stack.append("]")
                expect_token = True
                i += 1
                continue
            if ch in ("}", "]"):
                if not stack or stack[-1] != ch:
                    return "invalid", stack, quote, expect_token
                stack.pop()
                if not stack:
                    if _is_valid_trailing_after_node(text[i + 1:]):
                        return "closed", stack, "", False
                    return "invalid", stack, "", False
                expect_token = False
                after_json_key = True
                i += 1
                continue
            if ch == ",":
                expect_token = True
                i += 1
                continue
            if ch in (":", "?") and (
                i + 1 == n or text[i + 1] in (" ", "\t", ",", "}", "]", "{", "[")
            ):
                expect_token = True
                i += 1
                continue
            expect_token = False
            i += 1
            continue

        # Inside a plain scalar or right after a closed node inside flow.
        if ch == "{":
            stack.append("}")
            expect_token = True
            after_json_key = False
            i += 1
        elif ch == "[":
            stack.append("]")
            expect_token = True
            after_json_key = False
            i += 1
        elif ch in ("}", "]"):
            if not stack or stack[-1] != ch:
                return "invalid", stack, quote, expect_token
            stack.pop()
            if not stack:
                if _is_valid_trailing_after_node(text[i + 1:]):
                    return "closed", stack, "", False
                return "invalid", stack, "", False
            expect_token = False
            after_json_key = True
            i += 1
        elif ch == ",":
            expect_token = True
            after_json_key = False
            i += 1
        elif ch == ":" and (
            after_json_key
            or i + 1 == n
            or text[i + 1] in (" ", "\t", ",", "}", "]", "{", "[")
        ):
            expect_token = True
            after_json_key = False
            i += 1
        else:
            after_json_key = False
            i += 1

    if not stack:
        return "invalid", stack, quote, expect_token
    return "open", stack, quote, expect_token


def _parse_single_line_flow_list(rest):
    """Parse a single-line flow sequence after 'enabled:'.

    Returns (leading_ws, inner, trailing) if rest is a single-line '[...]'
    (with optional trailing comment), ("multiline", None, None) if it starts a
    multi-line '[', or (None, None, None) otherwise.
    """
    stripped_lead = rest.lstrip(" \t")
    leading_ws = rest[: len(rest) - len(stripped_lead)]
    if not stripped_lead.startswith("["):
        return None, None, None
    quote = ""
    depth = 0
    i = 0
    n = len(stripped_lead)
    expect_token = True
    while i < n:
        if quote:
            q_status, next_i = _scan_quoted_scalar(stripped_lead, quote, i)
            if q_status == "open":
                return "multiline", None, None
            quote = ""
            expect_token = False
            i = next_i
            continue
        ch = stripped_lead[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "#" and (i == 0 or stripped_lead[i - 1] in (" ", "\t")):
            break
        if expect_token and ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "[":
            depth += 1
            expect_token = True
        elif ch == "]":
            depth -= 1
            if depth == 0:
                trailing = stripped_lead[i + 1:]
                if _is_valid_trailing_after_node(trailing):
                    return leading_ws, stripped_lead[1:i], trailing
                return "invalid", None, None
            expect_token = False
        elif ch in ("{", "}"):
            return "complex", None, None
        elif ch == ",":
            expect_token = True
        else:
            expect_token = False
        i += 1
    return "multiline", None, None


def _clean_flow_list(inner):
    items = []
    buf = []
    quote = ""
    i = 0
    n = len(inner)
    expect_token = True
    while i < n:
        ch = inner[i]
        if quote:
            buf.append(ch)
            if quote == '"' and ch == "\\" and i + 1 < n:
                i += 1
                buf.append(inner[i])
            elif quote == "'" and ch == "'" and i + 1 < n and inner[i + 1] == "'":
                i += 1
                buf.append(inner[i])
            elif ch == quote:
                quote = ""
                expect_token = False
        else:
            if ch in (" ", "\t"):
                buf.append(ch)
            elif expect_token and ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch in ("[", "]", "{", "}"):
                return None
            elif ch == ",":
                items.append("".join(buf).strip())
                buf = []
                expect_token = True
            else:
                buf.append(ch)
                expect_token = False
        i += 1
    if quote:
        return None
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    non_empty = [item for item in items if item]
    kept = []
    removed_any = False
    for item in non_empty:
        anchors, stripped_item = _strip_node_properties(item)
        if _unquote_flow_item(stripped_item) == "ws-ckpt":
            if anchors:
                raise CleanupError(
                    "cannot safely remove anchored ws-ckpt entry from plugins.enabled"
                )
            removed_any = True
        else:
            kept.append(item)
    return kept, removed_any


def _parse_block_scalar_header(text):
    """Return (True, explicit_indent_or_None) if text is a YAML block scalar header."""
    m = BLOCK_SCALAR_RE.match(text)
    if not m:
        return False, None
    digit = m.group(2) or m.group(3)
    return True, (int(digit) if digit else None)


def _extract_block_line_value(body, indent):
    """Extract the value portion of a YAML block line inside ws-ckpt:.

    Returns (value_text, is_top_level_value_line, block_parent_indent).
    """
    n = len(body)
    pos = indent
    saw_seq = False
    last_indicator_col = indent
    while pos < n and body[pos] in ("-", "?") and (
        pos + 1 == n or body[pos + 1] in (" ", "\t")
    ):
        saw_seq = True
        last_indicator_col = pos
        pos += 1
        while pos < n and body[pos] in (" ", "\t"):
            pos += 1

    s = body[pos:]
    item_col = pos
    if not s or s.startswith("#"):
        return "", False, last_indicator_col

    if s.startswith(":") and (len(s) == 1 or s[1] in (" ", "\t")):
        return s[1:].lstrip(" \t"), False, item_col

    _, after_props = _strip_node_properties(s)
    if after_props.startswith(("{", "[")):
        return after_props, not saw_seq, last_indicator_col
    if BLOCK_SCALAR_RE.match(after_props):
        return after_props, not saw_seq, last_indicator_col

    if s[0] in ("'", '"'):
        q_status, end_i = _scan_quoted_scalar(s, s[0], 1)
        if q_status == "open":
            return s, not saw_seq, item_col
        after_q = s[end_i:].lstrip(" \t")
        if after_q.startswith(":") and (
            len(after_q) == 1 or after_q[1] in (" ", "\t")
        ):
            return after_q[1:].lstrip(" \t"), False, item_col
        return s, not saw_seq, last_indicator_col

    if after_props.startswith(("'", '"')):
        q_status, end_i = _scan_quoted_scalar(after_props, after_props[0], 1)
        if q_status == "open":
            return after_props, not saw_seq, item_col
        after_q = after_props[end_i:].lstrip(" \t")
        if after_q.startswith(":") and (
            len(after_q) == 1 or after_q[1] in (" ", "\t")
        ):
            return after_q[1:].lstrip(" \t"), False, item_col
        return after_props, not saw_seq, last_indicator_col

    # Scan for mapping separator ':' followed by whitespace or EOL outside quotes.
    ap_len = len(after_props)
    for idx, ch in enumerate(after_props):
        if ch == "#" and (idx == 0 or after_props[idx - 1] in (" ", "\t")):
            break
        if ch == ":" and (idx + 1 == ap_len or after_props[idx + 1] in (" ", "\t")):
            return after_props[idx + 1:].lstrip(" \t"), False, item_col
    return "", False, last_indicator_col


def _replace_mapping_header_value(line, empty_value):
    body, eol = _split_eol(line)
    colon = body.index(":")
    after = body[colon + 1:]
    comment_match = re.match(r"^([ \t]*)(#.*)$", after)
    if comment_match:
        return f"{body[:colon + 1]} {empty_value} {comment_match.group(2)}{eol}"
    return f"{body[:colon + 1]} {empty_value}{eol}"


def _extract_anchors_and_aliases(entries):
    """Extract YAML anchors (&name), aliases (*name), and scan safety metadata."""
    anchors = set()
    aliases = set()
    unquoted_chunks = []
    complex_block_scalar_lines = []
    block_scalar_parent_indent = -1
    block_scalar_content_indent = None
    block_scalar_is_complex = False
    pending_block_parent_indent = None
    has_tab_indent = False
    flow_stack = []
    quote = ""
    expect_token = True
    after_json_key = False
    block_context_indent = 0
    key_start_col = None
    seen_mapping_colon = False
    seen_block_indicator = False
    seen_seq_or_explicit = False

    for line, pre_block_scalar in entries:
        body, _ = _split_eol(line)
        stripped = body.strip()
        is_blank = stripped == ""
        lead_len = len(body) - len(body.lstrip(" \t")) if not is_blank else 0
        if not is_blank and "\t" in body[:lead_len]:
            has_tab_indent = True
        indent = lead_len

        if pre_block_scalar:
            if pre_block_scalar == "complex":
                complex_block_scalar_lines.append(body)
            continue

        if block_scalar_parent_indent >= 0:
            if DOC_MARKER_RE.match(body):
                block_scalar_parent_indent = -1
                block_scalar_content_indent = None
                block_scalar_is_complex = False
                pending_block_parent_indent = None
            elif is_blank:
                if block_scalar_is_complex:
                    complex_block_scalar_lines.append(body)
                continue
            elif block_scalar_content_indent is None:
                if indent > block_scalar_parent_indent:
                    block_scalar_content_indent = indent
                    if block_scalar_is_complex:
                        complex_block_scalar_lines.append(body)
                    continue
                block_scalar_parent_indent = -1
                block_scalar_content_indent = None
                block_scalar_is_complex = False
            else:
                if indent >= block_scalar_content_indent:
                    if block_scalar_is_complex:
                        complex_block_scalar_lines.append(body)
                    continue
                block_scalar_parent_indent = -1
                block_scalar_content_indent = None
                block_scalar_is_complex = False

        if not quote and not flow_stack:
            if is_blank or stripped.startswith("#"):
                continue
            if DOC_MARKER_RE.match(body):
                pending_block_parent_indent = None
                continue
            expect_token = True
            after_json_key = False
            block_context_indent = indent
            key_start_col = None
            seen_mapping_colon = False
            seen_block_indicator = False
            seen_seq_or_explicit = False

        entered_block_scalar = False

        line_unquoted = []
        i = 0
        n = len(body)
        while i < n:
            if quote:
                q_status, next_i = _scan_quoted_scalar(body, quote, i)
                if q_status == "open":
                    line_unquoted.append(" ")
                    i = n
                    break
                quote = ""
                expect_token = False
                after_json_key = True
                line_unquoted.append(" ")
                i = next_i
                continue

            ch = body[i]
            if ch in (" ", "\t"):
                line_unquoted.append(ch)
                i += 1
                continue
            if ch == "#" and (i == 0 or body[i - 1] in (" ", "\t")):
                break

            if expect_token:
                after_json_key = False
                if ch == "&":
                    am = ANCHOR_NAME_RE.match(body, i + 1)
                    if am:
                        if not flow_stack and not seen_mapping_colon and key_start_col is None:
                            key_start_col = i
                        anchors.add(am.group(0))
                        line_unquoted.append(body[i:am.end()])
                        i = am.end()
                        continue
                if ch == "*":
                    am = ANCHOR_NAME_RE.match(body, i + 1)
                    if am:
                        if not flow_stack and not seen_mapping_colon and key_start_col is None:
                            key_start_col = i
                        aliases.add(am.group(0))
                        line_unquoted.append(body[i:am.end()])
                        i = am.end()
                        expect_token = False
                        after_json_key = True
                        continue
                if ch == "!":
                    tm = TAG_TOKEN_RE.match(body, i)
                    if tm:
                        if not flow_stack and not seen_mapping_colon and key_start_col is None:
                            key_start_col = i
                        line_unquoted.append(body[i:tm.end()])
                        i = tm.end()
                        continue
                if ch in ("'", '"'):
                    if not flow_stack and not seen_mapping_colon and key_start_col is None:
                        key_start_col = i
                    quote = ch
                    i += 1
                    continue
                if ch == "{":
                    flow_stack.append("}")
                    expect_token = True
                    line_unquoted.append(ch)
                    i += 1
                    continue
                if ch == "[":
                    flow_stack.append("]")
                    expect_token = True
                    line_unquoted.append(ch)
                    i += 1
                    continue
                if not flow_stack and ch in ("-", "?") and (
                    i + 1 == n or body[i + 1] in (" ", "\t")
                ):
                    block_context_indent = i
                    key_start_col = None
                    seen_block_indicator = True
                    seen_seq_or_explicit = True
                    expect_token = True
                    line_unquoted.append(ch)
                    i += 1
                    continue
                if ch == ":" and (
                    i + 1 == n
                    or body[i + 1] in (" ", "\t")
                    or (flow_stack and body[i + 1] in ",}]")
                ):
                    if not flow_stack and not seen_mapping_colon:
                        block_context_indent = (
                            key_start_col if key_start_col is not None else i
                        )
                        if key_start_col is None:
                            seen_seq_or_explicit = True
                        seen_mapping_colon = True
                    expect_token = True
                    line_unquoted.append(ch)
                    i += 1
                    continue
                if flow_stack and ch in ("}", "]"):
                    if flow_stack[-1] == ch:
                        flow_stack.pop()
                    expect_token = False
                    after_json_key = True
                    line_unquoted.append(ch)
                    i += 1
                    continue
                if flow_stack and ch == ",":
                    expect_token = True
                    line_unquoted.append(ch)
                    i += 1
                    continue
                if not flow_stack:
                    is_bs, explicit_indent = _parse_block_scalar_header(body[i:])
                    if is_bs:
                        is_standalone = (not seen_mapping_colon) and (not seen_block_indicator)
                        if (
                            is_standalone
                            and pending_block_parent_indent is not None
                            and pending_block_parent_indent < indent
                        ):
                            parent_ind = pending_block_parent_indent
                        else:
                            parent_ind = block_context_indent
                        block_scalar_parent_indent = parent_ind
                        block_scalar_content_indent = (
                            parent_ind + explicit_indent
                            if explicit_indent is not None
                            else None
                        )
                        block_scalar_is_complex = (
                            seen_seq_or_explicit
                            or is_standalone
                            or (not seen_mapping_colon)
                            or explicit_indent is not None
                        )
                        entered_block_scalar = True
                        pending_block_parent_indent = None
                        break
                    if not seen_mapping_colon and key_start_col is None:
                        key_start_col = i
                expect_token = False
                line_unquoted.append(ch)
                i += 1
                continue

            if ch == ":" and (
                after_json_key
                or i + 1 == n
                or body[i + 1] in (" ", "\t")
                or (flow_stack and body[i + 1] in ",}]")
            ):
                if not flow_stack and not seen_mapping_colon:
                    if key_start_col is not None:
                        block_context_indent = key_start_col
                    seen_mapping_colon = True
                expect_token = True
                after_json_key = False
                line_unquoted.append(ch)
                i += 1
            elif flow_stack and ch == ",":
                expect_token = True
                after_json_key = False
                line_unquoted.append(ch)
                i += 1
            elif flow_stack and ch == "{":
                flow_stack.append("}")
                expect_token = True
                after_json_key = False
                line_unquoted.append(ch)
                i += 1
            elif flow_stack and ch == "[":
                flow_stack.append("]")
                expect_token = True
                after_json_key = False
                line_unquoted.append(ch)
                i += 1
            elif flow_stack and ch in ("}", "]"):
                if flow_stack[-1] == ch:
                    flow_stack.pop()
                expect_token = False
                after_json_key = True
                line_unquoted.append(ch)
                i += 1
            else:
                after_json_key = False
                line_unquoted.append(ch)
                i += 1

        if line_unquoted:
            unquoted_chunks.append("".join(line_unquoted))

        if not entered_block_scalar and not quote and not flow_stack:
            if expect_token and (seen_mapping_colon or seen_block_indicator):
                pending_block_parent_indent = block_context_indent
            elif not (
                expect_token
                and pending_block_parent_indent is not None
                and indent > pending_block_parent_indent
            ):
                pending_block_parent_indent = None

    return {
        "anchors": anchors,
        "aliases": aliases,
        "unquoted": "\n".join(unquoted_chunks),
        "scan_clean": (not quote) and (not flow_stack),
        "has_tab_indent": has_tab_indent,
        "complex_block_scalar_lines": complex_block_scalar_lines,
    }


def _has_pyyaml():
    try:
        import yaml  # noqa: F401
    except ImportError:
        return False
    return True


def _yaml_equal(a, b, seen=None):
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if math.isnan(a) and math.isnan(b):
            return True
        return a == b
    if isinstance(a, (list, tuple)):
        if len(a) != len(b):
            return False
        if seen is None:
            seen = set()
        pair = (id(a), id(b))
        if pair in seen:
            return True
        seen.add(pair)
        try:
            return all(_yaml_equal(x, y, seen) for x, y in zip(a, b))
        finally:
            seen.remove(pair)
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        if seen is None:
            seen = set()
        pair = (id(a), id(b))
        if pair in seen:
            return True
        seen.add(pair)
        try:
            b_by_typed_key = {(type(k), k): v for k, v in b.items()}
            if len(b_by_typed_key) != len(b):
                return a == b
            for k, v in a.items():
                tk = (type(k), k)
                if tk not in b_by_typed_key:
                    return False
                if not _yaml_equal(v, b_by_typed_key[tk], seen):
                    return False
            return True
        finally:
            seen.remove(pair)
    return a == b


def _expected_after_docs(before_docs):
    expected = []
    for doc in before_docs:
        if isinstance(doc, dict) and isinstance(doc.get("plugins"), dict):
            new_doc = dict(doc)
            new_plugins = dict(doc["plugins"])
            new_plugins.pop("ws-ckpt", None)
            if isinstance(new_plugins.get("enabled"), list):
                new_plugins["enabled"] = [
                    item
                    for item in new_plugins["enabled"]
                    if not (type(item) is str and item == "ws-ckpt")
                ]
            new_doc["plugins"] = new_plugins
            expected.append(new_doc)
        else:
            expected.append(doc)
    return expected


def _verify_with_pyyaml(original, cleaned, removed_line_nums, kept_line_nums):
    try:
        import yaml
    except ImportError:
        return

    # 1. Exact lexer-level anchor/alias check via yaml.scan when original scans cleanly.
    try:
        tokens = list(yaml.scan(original))
    except yaml.YAMLError:
        tokens = None
    if tokens is not None:
        removed_anchors = set()
        kept_aliases = set()
        for tok in tokens:
            line_no = tok.start_mark.line
            if isinstance(tok, yaml.AnchorToken) and line_no in removed_line_nums:
                removed_anchors.add(tok.value)
            elif isinstance(tok, yaml.AliasToken) and line_no in kept_line_nums:
                kept_aliases.add(tok.value)
        conflicts = sorted(removed_anchors & kept_aliases)
        if conflicts:
            names = ", ".join(f"&{name}" for name in conflicts)
            raise CleanupError(
                f"cannot safely remove plugins.ws-ckpt because YAML anchor(s) "
                f"{names} are referenced elsewhere in config.yaml. Original file "
                f"was left unchanged. Resolve the alias reference(s) and re-run "
                f"uninstall, or edit config.yaml manually."
            )

    # 2. Full YAML parse & semantic preservation check.
    before_docs = None
    used_compose_only = False
    try:
        before_docs = list(yaml.safe_load_all(original))
    except yaml.constructor.ConstructorError:
        # Custom YAML tags: verify structural validity via compose_all instead.
        try:
            list(yaml.compose_all(original))
            used_compose_only = True
        except yaml.YAMLError as exc:
            if cleaned != original:
                raise CleanupError(
                    f"original config.yaml is not valid YAML ({exc}); "
                    f"refusing to modify it."
                ) from exc
            return
    except yaml.YAMLError as exc:
        if cleaned != original:
            raise CleanupError(
                f"original config.yaml is not valid YAML ({exc}); "
                f"refusing to modify it."
            ) from exc
        return

    if used_compose_only:
        try:
            list(yaml.compose_all(cleaned))
        except yaml.YAMLError as exc:
            raise CleanupError(
                f"cleaned config.yaml failed YAML validation ({exc}); "
                f"original file was left unchanged."
            ) from exc
        return

    try:
        after_docs = list(yaml.safe_load_all(cleaned))
    except yaml.YAMLError as exc:
        raise CleanupError(
            f"cleaned config.yaml failed YAML validation ({exc}); "
            f"original file was left unchanged."
        ) from exc

    expected_docs = _expected_after_docs(before_docs)
    if not _yaml_equal(after_docs, expected_docs):
        raise CleanupError(
            "config.yaml cleanup could not preserve unrelated YAML semantics "
            "or remove all ws-ckpt plugin references safely (e.g., YAML "
            "anchors/aliases, merge keys, or unsupported flow syntax). "
            "Original file was left unchanged; please edit config.yaml manually."
        )


def _clean_config_text(original):
    lines = original.splitlines(keepends=True)
    out = []
    kept_entries = []
    removed_entries = []
    removed_line_nums = set()
    kept_line_nums = set()

    in_plugins = False
    plugins_indent = -1
    plugins_header_idx = -1
    plugins_child_indent = None
    plugins_has_kept_content = False
    plugins_removed_any = False

    mode = "normal"  # "normal" | "skip_ws_ckpt" | "in_enabled" | "skip_unsupported_plugins" | "in_multiline_enabled_flow" | "in_unsupported_enabled"
    skip_indent = -1
    skip_kind = "block"
    skip_block_seen_content = False
    skip_flow_stack = []
    skip_quote = ""
    skip_flow_expect_token = True
    skip_block_scalar_parent_indent = -1
    skip_block_scalar_content_indent = None
    skip_block_scalar_is_top = False
    skip_block_scalar_is_complex = False
    skip_trivia = []  # list of (line_idx, line)

    enabled_indent = -1
    enabled_header = ""
    enabled_header_idx = -1
    enabled_lines = []  # list of (line_idx, line)
    enabled_kept_item = False
    enabled_removed_any = False

    unsupported_flow_stack = []
    unsupported_quote = ""
    unsupported_expect_token = True
    unsupported_indent = -1
    unsupported_buf = []

    def _buffer_mentions_ws_ckpt(buf):
        for _, raw_line in buf:
            b, _ = _split_eol(raw_line)
            if b.lstrip(" \t").startswith("#"):
                continue
            # Strip trailing inline comments outside quotes before checking.
            in_q = ""
            cut = len(b)
            i = 0
            while i < len(b):
                ch = b[i]
                if in_q:
                    if in_q == '"' and ch == "\\":
                        i += 2
                        continue
                    if in_q == "'" and ch == "'" and i + 1 < len(b) and b[i + 1] == "'":
                        i += 2
                        continue
                    if ch == in_q:
                        in_q = ""
                else:
                    if ch in ("'", '"') and (
                        i == 0 or b[i - 1] in (" ", "\t", "{", "[", ",", ":", "?")
                    ):
                        in_q = ch
                    elif ch == "#" and (i == 0 or b[i - 1] in (" ", "\t")):
                        cut = i
                        break
                i += 1
            if WS_CKPT_WORD_RE.search(b[:cut]):
                return True
        return False

    def emit_kept(line_idx, line_text):
        out.append(line_text)
        kept_entries.append((line_text, None))
        if line_idx >= 0:
            kept_line_nums.add(line_idx)

    def record_removed(line_idx, line_text, block_scalar_kind=None):
        removed_entries.append((line_text, block_scalar_kind))
        if line_idx >= 0:
            removed_line_nums.add(line_idx)

    def try_enter_plugins_header(line_idx, line_text, body_text):
        nonlocal in_plugins, plugins_indent, plugins_header_idx
        nonlocal plugins_child_indent, plugins_has_kept_content, plugins_removed_any
        nonlocal mode, unsupported_flow_stack, unsupported_quote
        nonlocal unsupported_expect_token, unsupported_buf
        pm = PLUGINS_ANY_KEY_RE.match(body_text)
        if not pm:
            return False
        rest_p = (pm.group(2) or "").strip()
        if rest_p == "" or rest_p.startswith("#"):
            in_plugins = True
            plugins_indent = 0
            plugins_header_idx = len(out)
            plugins_child_indent = None
            plugins_has_kept_content = False
            plugins_removed_any = False
            emit_kept(line_idx, line_text)
            return True
        _, after_p = _strip_node_properties(rest_p)
        if after_p.startswith("{"):
            status, fstack, fquote, fexpect = _scan_flow_fragment(
                after_p, [], "", True
            )
            if status == "invalid":
                raise CleanupError(
                    "cannot safely parse flow mapping for plugins:; "
                    "original file was left unchanged."
                )
            if status == "closed":
                if _buffer_mentions_ws_ckpt([(line_idx, rest_p)]):
                    raise CleanupError(
                        "flow mapping for plugins: referencing ws-ckpt cannot "
                        "be rewritten automatically; original file was left "
                        "unchanged. Please remove ws-ckpt entries manually."
                    )
                emit_kept(line_idx, line_text)
                return True
            mode = "skip_unsupported_plugins"
            unsupported_flow_stack = fstack
            unsupported_quote = fquote
            unsupported_expect_token = fexpect
            unsupported_buf = [(line_idx, line_text)]
            return True
        if rest_p.startswith(("&", "!")):
            mode = "skip_unsupported_plugins"
            unsupported_flow_stack = []
            unsupported_quote = ""
            unsupported_expect_token = True
            unsupported_buf = [(line_idx, line_text)]
            return True
        return False

    def start_ws_ckpt_value(val_text, parent_indent, is_top, is_complex_ctx=False):
        nonlocal skip_kind, skip_flow_stack, skip_quote, skip_flow_expect_token
        nonlocal skip_block_scalar_parent_indent, skip_block_scalar_content_indent
        nonlocal skip_block_scalar_is_top, skip_block_scalar_is_complex
        _, rem = _strip_node_properties(val_text)
        if rem == "" or rem.startswith("#"):
            if is_top:
                skip_kind = "block"
            return
        is_bs, explicit_indent = _parse_block_scalar_header(rem)
        if is_bs:
            skip_kind = "block_scalar"
            skip_block_scalar_parent_indent = parent_indent
            skip_block_scalar_content_indent = (
                parent_indent + explicit_indent
                if explicit_indent is not None
                else None
            )
            skip_block_scalar_is_top = is_top
            skip_block_scalar_is_complex = is_complex_ctx or (explicit_indent is not None)
            return
        if rem[0] in ("{", "["):
            status, fstack, fquote, fexpect = _scan_flow_fragment(rem, [], "", True)
            if status == "invalid":
                raise CleanupError(
                    "cannot safely identify flow collection boundary in plugins.ws-ckpt; "
                    "original file was left unchanged."
                )
            if status == "open":
                skip_kind = "top_flow" if is_top else "nested_flow"
                skip_flow_stack = fstack
                skip_quote = fquote
                skip_flow_expect_token = fexpect
            else:
                if is_top:
                    skip_kind = "closed_scalar_or_flow"
            return
        if rem[0] in ("'", '"'):
            q_status, end_i = _scan_quoted_scalar(rem, rem[0], 1)
            if q_status == "open":
                skip_kind = "top_quote" if is_top else "nested_quote"
                skip_quote = rem[0]
            else:
                if not _is_valid_trailing_after_node(rem[end_i:]):
                    raise CleanupError(
                        "cannot safely identify quoted scalar boundary in plugins.ws-ckpt; "
                        "original file was left unchanged."
                    )
                if is_top:
                    skip_kind = "closed_scalar_or_flow"
            return
        if rem[0] == "*":
            am = ANCHOR_NAME_RE.match(rem, 1)
            if not am or not _is_valid_trailing_after_node(rem[am.end():]):
                raise CleanupError(
                    "cannot safely identify alias boundary in plugins.ws-ckpt; "
                    "original file was left unchanged."
                )
            if is_top:
                skip_kind = "closed_scalar_or_flow"
            return
        if is_top:
            skip_kind = "plain"

    def flush_skip_ws_ckpt():
        nonlocal mode, skip_indent, skip_kind, skip_block_seen_content
        nonlocal skip_flow_stack, skip_quote, skip_flow_expect_token
        nonlocal skip_block_scalar_parent_indent, skip_block_scalar_content_indent
        nonlocal skip_block_scalar_is_top, skip_block_scalar_is_complex, skip_trivia
        if skip_kind in ("top_flow", "nested_flow"):
            raise CleanupError(
                "unterminated multi-line flow collection in plugins.ws-ckpt; "
                "original file was left unchanged."
            )
        if skip_kind in ("top_quote", "nested_quote"):
            raise CleanupError(
                "unterminated multi-line quoted scalar in plugins.ws-ckpt; "
                "original file was left unchanged."
            )
        for tidx, tline in skip_trivia:
            emit_kept(tidx, tline)
        skip_trivia = []
        skip_indent = -1
        skip_kind = "block"
        skip_block_seen_content = False
        skip_flow_stack = []
        skip_quote = ""
        skip_flow_expect_token = True
        skip_block_scalar_parent_indent = -1
        skip_block_scalar_content_indent = None
        skip_block_scalar_is_top = False
        skip_block_scalar_is_complex = False
        mode = "normal"

    def flush_enabled():
        nonlocal mode, enabled_indent, enabled_header, enabled_header_idx
        nonlocal enabled_lines, enabled_kept_item, enabled_removed_any
        nonlocal plugins_has_kept_content
        if enabled_removed_any and not enabled_kept_item:
            emit_kept(enabled_header_idx, _replace_mapping_header_value(enabled_header, "[]"))
        else:
            emit_kept(enabled_header_idx, enabled_header)
        for eidx, eline in enabled_lines:
            emit_kept(eidx, eline)
        plugins_has_kept_content = True
        enabled_header = ""
        enabled_header_idx = -1
        enabled_lines = []
        enabled_indent = -1
        enabled_kept_item = False
        enabled_removed_any = False
        mode = "normal"

    def flush_unsupported_enabled():
        nonlocal mode, unsupported_indent, unsupported_buf, plugins_has_kept_content
        if _buffer_mentions_ws_ckpt(unsupported_buf):
            raise CleanupError(
                "anchored or tagged plugins.enabled referencing ws-ckpt cannot "
                "be rewritten automatically; original file was left unchanged. "
                "Please remove ws-ckpt from plugins.enabled manually."
            )
        for uidx, uline in unsupported_buf:
            emit_kept(uidx, uline)
        plugins_has_kept_content = True
        unsupported_buf = []
        unsupported_indent = -1
        mode = "normal"

    def flush_plugins():
        nonlocal in_plugins, plugins_indent, plugins_header_idx
        nonlocal plugins_child_indent, plugins_has_kept_content, plugins_removed_any
        if mode == "skip_ws_ckpt":
            flush_skip_ws_ckpt()
        elif mode == "in_enabled":
            flush_enabled()
        elif mode == "in_unsupported_enabled":
            flush_unsupported_enabled()
        elif mode == "in_multiline_enabled_flow":
            raise CleanupError(
                "unterminated multi-line flow list in plugins.enabled; "
                "original file was left unchanged."
            )
        if plugins_removed_any and not plugins_has_kept_content and plugins_header_idx >= 0:
            replaced = _replace_mapping_header_value(out[plugins_header_idx], "{}")
            out[plugins_header_idx] = replaced
            kept_entries[plugins_header_idx] = (replaced, None)
        in_plugins = False
        plugins_indent = -1
        plugins_header_idx = -1
        plugins_child_indent = None
        plugins_has_kept_content = False
        plugins_removed_any = False

    for line_idx, line in enumerate(lines):
        body, eol = _split_eol(line)
        stripped = body.strip()
        is_blank = stripped == ""
        is_comment = stripped.startswith("#")
        indent = len(body) - len(body.lstrip(" \t")) if not is_blank else 0

        # Active multi-line flow collection or quoted scalar inside ws-ckpt: must
        # be consumed regardless of indentation (even closing '}' at indent <= skip_indent
        # or column 0) and regardless of blank/comment-like lines.
        if in_plugins and mode == "skip_ws_ckpt" and skip_kind in ("top_flow", "nested_flow"):
            status, skip_flow_stack, skip_quote, skip_flow_expect_token = _scan_flow_fragment(
                body, skip_flow_stack, skip_quote, skip_flow_expect_token
            )
            if status == "invalid":
                raise CleanupError(
                    "cannot safely identify multi-line flow boundary in plugins.ws-ckpt; "
                    "original file was left unchanged."
                )
            record_removed(line_idx, line)
            if status == "closed":
                skip_kind = "closed_scalar_or_flow" if skip_kind == "top_flow" else "block"
            continue

        if in_plugins and mode == "skip_ws_ckpt" and skip_kind in ("top_quote", "nested_quote"):
            q_status, end_i = _scan_quoted_scalar(body, skip_quote, 0)
            record_removed(line_idx, line)
            if q_status == "closed":
                if not _is_valid_trailing_after_node(body[end_i:]):
                    raise CleanupError(
                        "cannot safely identify multi-line quoted scalar boundary in plugins.ws-ckpt; "
                        "original file was left unchanged."
                    )
                skip_quote = ""
                skip_kind = "closed_scalar_or_flow" if skip_kind == "top_quote" else "block"
            continue

        if in_plugins and mode == "skip_ws_ckpt" and skip_kind == "block_scalar":
            bs_kind = "complex" if skip_block_scalar_is_complex else "ordinary"
            if DOC_MARKER_RE.match(body):
                skip_block_scalar_parent_indent = -1
                skip_block_scalar_content_indent = None
                skip_kind = "closed_scalar_or_flow" if skip_block_scalar_is_top else "block"
                skip_block_scalar_is_top = False
                skip_block_scalar_is_complex = False
            elif is_blank:
                record_removed(line_idx, line, block_scalar_kind=bs_kind)
                continue
            elif skip_block_scalar_content_indent is None:
                if indent > skip_block_scalar_parent_indent:
                    skip_block_scalar_content_indent = indent
                    record_removed(line_idx, line, block_scalar_kind=bs_kind)
                    continue
                skip_block_scalar_parent_indent = -1
                skip_block_scalar_content_indent = None
                skip_kind = "closed_scalar_or_flow" if skip_block_scalar_is_top else "block"
                skip_block_scalar_is_top = False
                skip_block_scalar_is_complex = False
            else:
                if indent >= skip_block_scalar_content_indent:
                    record_removed(line_idx, line, block_scalar_kind=bs_kind)
                    continue
                skip_block_scalar_parent_indent = -1
                skip_block_scalar_content_indent = None
                skip_kind = "closed_scalar_or_flow" if skip_block_scalar_is_top else "block"
                skip_block_scalar_is_top = False
                skip_block_scalar_is_complex = False

        if in_plugins and mode == "in_multiline_enabled_flow":
            status, unsupported_flow_stack, unsupported_quote, unsupported_expect_token = (
                _scan_flow_fragment(
                    body, unsupported_flow_stack, unsupported_quote, unsupported_expect_token
                )
            )
            if status == "invalid":
                raise CleanupError(
                    "cannot safely parse multi-line flow list in plugins.enabled; "
                    "original file was left unchanged."
                )
            unsupported_buf.append((line_idx, line))
            if status == "closed":
                if _buffer_mentions_ws_ckpt(unsupported_buf):
                    raise CleanupError(
                        "multi-line flow list in plugins.enabled referencing ws-ckpt "
                        "cannot be rewritten automatically; original file was left "
                        "unchanged. Please remove ws-ckpt from plugins.enabled manually."
                    )
                for uidx, uline in unsupported_buf:
                    emit_kept(uidx, uline)
                plugins_has_kept_content = True
                unsupported_buf = []
                mode = "normal"
            continue

        if mode == "skip_unsupported_plugins":
            if unsupported_flow_stack:
                status, unsupported_flow_stack, unsupported_quote, unsupported_expect_token = (
                    _scan_flow_fragment(
                        body, unsupported_flow_stack, unsupported_quote, unsupported_expect_token
                    )
                )
                if status == "invalid":
                    raise CleanupError(
                        "cannot safely parse flow mapping in plugins:; "
                        "original file was left unchanged."
                    )
                unsupported_buf.append((line_idx, line))
                if status == "closed":
                    if _buffer_mentions_ws_ckpt(unsupported_buf):
                        raise CleanupError(
                            "flow mapping for plugins: referencing ws-ckpt cannot be "
                            "rewritten automatically; original file was left unchanged. "
                            "Please remove ws-ckpt entries manually."
                        )
                    for uidx, uline in unsupported_buf:
                        emit_kept(uidx, uline)
                    unsupported_buf = []
                    mode = "normal"
                continue
            if is_blank or is_comment or indent > 0:
                unsupported_buf.append((line_idx, line))
                continue
            if _buffer_mentions_ws_ckpt(unsupported_buf):
                raise CleanupError(
                    "anchored or tagged plugins: mapping referencing ws-ckpt cannot be "
                    "rewritten automatically; original file was left unchanged. "
                    "Please remove ws-ckpt entries manually."
                )
            for uidx, uline in unsupported_buf:
                emit_kept(uidx, uline)
            unsupported_buf = []
            mode = "normal"

        if not in_plugins:
            if not is_blank and not is_comment and indent == 0:
                if try_enter_plugins_header(line_idx, line, body):
                    continue
            emit_kept(line_idx, line)
            continue

        # Blank and comment-only lines never terminate YAML blocks.
        if is_blank or is_comment:
            if mode == "skip_ws_ckpt":
                if is_blank or indent <= skip_indent:
                    skip_trivia.append((line_idx, line))
                else:
                    record_removed(line_idx, line)
            elif mode == "in_enabled":
                enabled_lines.append((line_idx, line))
            elif mode == "in_unsupported_enabled":
                unsupported_buf.append((line_idx, line))
            else:
                emit_kept(line_idx, line)
            continue

        # Non-comment content at or above plugins: indent exits the plugins block.
        if indent <= plugins_indent:
            flush_plugins()
            if indent == 0 and try_enter_plugins_header(line_idx, line, body):
                continue
            emit_kept(line_idx, line)
            continue

        if mode == "skip_ws_ckpt":
            is_same_indent_seq = (
                skip_kind == "block"
                and indent == skip_indent
                and (stripped == "-" or stripped.startswith(("- ", "-\t")))
            )
            if indent > skip_indent or is_same_indent_seq:
                if skip_kind == "closed_scalar_or_flow":
                    raise CleanupError(
                        "unexpected indented line after closed plugins.ws-ckpt value; "
                        "original file was left unchanged."
                    )
                kept_trivia = []
                for tidx, tline in skip_trivia:
                    if tline.strip():
                        kept_trivia.append((tidx, tline))
                    else:
                        record_removed(tidx, tline)
                skip_trivia = kept_trivia
                record_removed(line_idx, line)
                if skip_kind == "block":
                    val_text, is_top_val, bs_parent_indent = _extract_block_line_value(
                        body, indent
                    )
                    is_first_top = (not skip_block_seen_content) and is_top_val
                    skip_block_seen_content = True
                    if val_text:
                        effective_parent = skip_indent if is_first_top else bs_parent_indent
                        is_complex_bs = (
                            is_first_top
                            or bs_parent_indent != indent
                            or stripped.startswith(("-", "?", ":"))
                        )
                        start_ws_ckpt_value(
                            val_text,
                            effective_parent,
                            is_top=is_first_top,
                            is_complex_ctx=is_complex_bs,
                        )
                continue
            flush_skip_ws_ckpt()

        if mode == "in_enabled":
            is_same_indent_seq = indent == enabled_indent and (
                stripped == "-" or stripped.startswith(("- ", "-\t"))
            )
            if indent > enabled_indent or is_same_indent_seq:
                if ENABLED_ITEM_RE.match(body):
                    enabled_removed_any = True
                    plugins_removed_any = True
                    record_removed(line_idx, line)
                elif ENABLED_DECORATED_WS_CKPT_RE.match(body):
                    raise CleanupError(
                        "cannot safely remove anchored or tagged ws-ckpt entry from "
                        "plugins.enabled; original file was left unchanged."
                    )
                else:
                    enabled_kept_item = True
                    enabled_lines.append((line_idx, line))
                continue
            flush_enabled()

        if mode == "in_unsupported_enabled":
            is_same_indent_seq = indent == unsupported_indent and (
                stripped == "-" or stripped.startswith(("- ", "-\t"))
            )
            if indent > unsupported_indent or is_same_indent_seq:
                unsupported_buf.append((line_idx, line))
                continue
            flush_unsupported_enabled()

        if plugins_child_indent is None:
            plugins_child_indent = indent

        if indent == plugins_child_indent:
            wm = WS_CKPT_KEY_RE.match(body)
            if wm:
                mode = "skip_ws_ckpt"
                skip_indent = indent
                skip_kind = "block"
                skip_block_seen_content = False
                skip_flow_stack = []
                skip_quote = ""
                skip_flow_expect_token = True
                skip_block_scalar_parent_indent = -1
                skip_block_scalar_content_indent = None
                skip_block_scalar_is_top = False
                skip_block_scalar_is_complex = False
                skip_trivia = []
                plugins_removed_any = True
                record_removed(line_idx, line)
                rest_w = wm.group(2) or ""
                start_ws_ckpt_value(rest_w, indent, is_top=True)
                continue

            em = ENABLED_KEY_RE.match(body)
            if em:
                indent_str, key_tok, rest = em.group(1), em.group(2), em.group(3) or ""
                rest_stripped = rest.strip()
                if rest_stripped == "" or rest_stripped.startswith("#"):
                    mode = "in_enabled"
                    enabled_indent = indent
                    enabled_header = line
                    enabled_header_idx = line_idx
                    enabled_lines = []
                    enabled_kept_item = False
                    enabled_removed_any = False
                    continue
                if rest_stripped.startswith(("&", "!")):
                    _, after_e = _strip_node_properties(rest_stripped)
                    if after_e.startswith("["):
                        status, fstack, fquote, fexpect = _scan_flow_fragment(
                            after_e, [], "", True
                        )
                        if status == "invalid":
                            raise CleanupError(
                                "cannot safely parse flow list in plugins.enabled; "
                                "original file was left unchanged."
                            )
                        if status == "closed":
                            if _buffer_mentions_ws_ckpt([(line_idx, rest_stripped)]):
                                raise CleanupError(
                                    "anchored or tagged plugins.enabled referencing ws-ckpt "
                                    "cannot be rewritten automatically; original file was "
                                    "left unchanged. Please remove ws-ckpt manually."
                                )
                            plugins_has_kept_content = True
                            emit_kept(line_idx, line)
                            continue
                        mode = "in_multiline_enabled_flow"
                        unsupported_flow_stack = fstack
                        unsupported_quote = fquote
                        unsupported_expect_token = fexpect
                        unsupported_buf = [(line_idx, line)]
                        continue
                    mode = "in_unsupported_enabled"
                    unsupported_indent = indent
                    unsupported_buf = [(line_idx, line)]
                    continue
                lead_ws, inner, trailing = _parse_single_line_flow_list(rest)
                if lead_ws == "invalid":
                    raise CleanupError(
                        "cannot safely parse flow list in plugins.enabled; "
                        "original file was left unchanged."
                    )
                if lead_ws == "multiline":
                    status, fstack, fquote, fexpect = _scan_flow_fragment(
                        rest_stripped, [], "", True
                    )
                    if status == "invalid":
                        raise CleanupError(
                            "cannot safely parse multi-line flow list in plugins.enabled; "
                            "original file was left unchanged."
                        )
                    mode = "in_multiline_enabled_flow"
                    unsupported_flow_stack = fstack
                    unsupported_quote = fquote
                    unsupported_expect_token = fexpect
                    unsupported_buf = [(line_idx, line)]
                    continue
                if lead_ws not in (None, "complex"):
                    cleaned_list = _clean_flow_list(inner)
                    if cleaned_list is not None:
                        kept_items, removed = cleaned_list
                        if removed:
                            plugins_removed_any = True
                            new_line = (
                                f"{indent_str}{key_tok}:{lead_ws}"
                                f"[{', '.join(kept_items)}]{trailing}{eol}"
                            )
                            emit_kept(line_idx, new_line)
                            plugins_has_kept_content = True
                            continue

        plugins_has_kept_content = True
        emit_kept(line_idx, line)

    if mode == "skip_unsupported_plugins":
        if unsupported_flow_stack:
            raise CleanupError(
                "unterminated flow mapping in plugins:; original file was left unchanged."
            )
        if _buffer_mentions_ws_ckpt(unsupported_buf):
            raise CleanupError(
                "anchored or tagged plugins: mapping referencing ws-ckpt cannot be "
                "rewritten automatically; original file was left unchanged. "
                "Please remove ws-ckpt entries manually."
            )
        for uidx, uline in unsupported_buf:
            emit_kept(uidx, uline)

    if in_plugins:
        flush_plugins()

    cleaned = "".join(out)

    has_pyyaml = _has_pyyaml()

    # Pure-Python anchor/alias safety check (works even without PyYAML).
    if removed_entries:
        removed_info = _extract_anchors_and_aliases(removed_entries)
        removed_anchors = set(removed_info["anchors"])
        if not has_pyyaml:
            removed_anchors |= set(CONSERVATIVE_ANCHOR_RE.findall(removed_info["unquoted"]))
            if removed_info["complex_block_scalar_lines"]:
                removed_bs_text = "\n".join(removed_info["complex_block_scalar_lines"])
                removed_anchors |= set(CONSERVATIVE_ANCHOR_RE.findall(removed_bs_text))
        if removed_anchors:
            kept_info = _extract_anchors_and_aliases(kept_entries)
            kept_aliases = set(kept_info["aliases"])
            if not has_pyyaml:
                kept_aliases |= set(CONSERVATIVE_ALIAS_RE.findall(kept_info["unquoted"]))
            conflicts = sorted(removed_anchors & kept_aliases)
            if conflicts:
                names = ", ".join(f"&{name}" for name in conflicts)
                raise CleanupError(
                    f"cannot safely remove plugins.ws-ckpt because YAML anchor(s) "
                    f"{names} are referenced elsewhere in config.yaml. Original "
                    f"file was left unchanged. Resolve the alias reference(s) and "
                    f"re-run uninstall, or edit config.yaml manually."
                )
            if not has_pyyaml:
                kept_bs_conflicts = set()
                if kept_info["complex_block_scalar_lines"]:
                    kept_bs_text = "\n".join(kept_info["complex_block_scalar_lines"])
                    kept_bs_conflicts = (
                        set(CONSERVATIVE_ALIAS_RE.findall(kept_bs_text)) & removed_anchors
                    )
                if (
                    not removed_info["scan_clean"]
                    or not kept_info["scan_clean"]
                    or removed_info["has_tab_indent"]
                    or kept_info["has_tab_indent"]
                    or kept_bs_conflicts
                ):
                    names = ", ".join(f"&{name}" for name in sorted(removed_anchors))
                    raise CleanupError(
                        f"cannot safely verify whether YAML anchor(s) {names} in "
                        f"plugins.ws-ckpt are referenced elsewhere without PyYAML "
                        f"because the remaining YAML contains complex or ambiguous "
                        f"syntax (e.g. complex block scalars, tabs, or unclosed "
                        f"constructs). Original file was left unchanged. Install "
                        f"PyYAML or edit config.yaml manually."
                    )

    # When PyYAML is installed, verify exact syntax, anchors, and semantics.
    _verify_with_pyyaml(original, cleaned, removed_line_nums, kept_line_nums)

    return cleaned


def _write_atomic_preserving_mode(path, content):
    target = (
        os.path.realpath(path)
        if os.path.islink(path) and os.path.exists(path)
        else path
    )
    target_dir = os.path.dirname(target) or "."
    try:
        keep_mode = stat.S_IMODE(os.stat(target).st_mode)
    except OSError:
        keep_mode = 0o600
    fd = None
    staging = None
    try:
        try:
            fd, staging = tempfile.mkstemp(
                dir=target_dir,
                prefix=f".{os.path.basename(target)}.",
                suffix=".tmp",
            )
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                raise CleanupError(
                    f"cannot atomically update {target}: parent directory "
                    f"{target_dir} is not writable ({exc.strerror or exc}). "
                    f"Original file was left unchanged. Grant write permission "
                    f"to {target_dir} and re-run uninstall, or remove the "
                    f"ws-ckpt entries from {target} manually."
                ) from exc
            raise CleanupError(
                f"cannot create temporary file in {target_dir} for {target}: {exc}"
            ) from exc
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            fd = None
            handle.write(content)
            handle.flush()
            if keep_mode != 0o600 and hasattr(os, "fchmod"):
                try:
                    os.fchmod(handle.fileno(), keep_mode)
                except OSError:
                    pass
            os.fsync(handle.fileno())
        if keep_mode != 0o600 and not hasattr(os, "fchmod"):
            try:
                os.chmod(staging, keep_mode)
            except OSError:
                pass
        try:
            os.replace(staging, target)
            staging = None
        except OSError as exc:
            raise CleanupError(
                f"cannot replace {target} atomically: {exc}. "
                f"Original file was left unchanged."
            ) from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging is not None:
            try:
                os.unlink(staging)
            except OSError:
                pass


def main():
    path = sys.argv[1]
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            original = f.read()
        cleaned = _clean_config_text(original)
        if cleaned != original:
            _write_atomic_preserving_mode(path, cleaned)
            print(f"ws-ckpt config removed from {path}")
    except (CleanupError, OSError, UnicodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
PYEOF
    if [ "$config_rc" -ne 0 ]; then
        echo "Error: failed to clean ws-ckpt config from $HERMES_CONFIG (exit code $config_rc); aborting uninstall so plugin/skill files remain consistent." >&2
        echo "Recovery: resolve the error above and re-run uninstall, or remove the ws-ckpt entries from $HERMES_CONFIG manually." >&2
        exit "$config_rc"
    fi
fi

# 2. Remove plugin symlink
if [ -L "$PLUGIN_DST" ] || [ -d "$PLUGIN_DST" ]; then
    rm -rf "$PLUGIN_DST"
    echo "plugin removed: $PLUGIN_DST"
fi

# 3. Remove skill if exists
if [ -d "$SKILL_DST" ]; then
    rm -rf "$SKILL_DST"
    echo "skill removed: $SKILL_DST"
fi
