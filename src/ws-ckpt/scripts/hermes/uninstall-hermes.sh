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

if [ "$DRY_RUN" = "1" ]; then
    if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
        echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} timeout --kill-after=5s 30s $HERMES_BIN plugins disable ws-ckpt"
        echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} $HERMES_BIN plugins remove ws-ckpt"
    else
        echo "DRY-RUN: hermes CLI not found; skip CLI disable/remove"
    fi
    echo "DRY-RUN: rm -rf $PLUGIN_DST"
    echo "DRY-RUN: update ${HERMES_HOME%/}/config.yaml to remove ws-ckpt entries"
    echo "DRY-RUN: rm -rf $SKILL_DST"
    exit 0
fi

if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
    # A stalled gateway reload must not prevent local cleanup.
    HERMES_HOME="${HERMES_HOME%/}" timeout --kill-after=5s 30s "$HERMES_BIN" plugins disable ws-ckpt 2>/dev/null || {
        echo "Warning: hermes plugins disable failed or timed out; continuing local cleanup. Restart the Hermes gateway if needed." >&2
    }
fi

# 1. Remove plugin symlink
if [ -L "$PLUGIN_DST" ] || [ -d "$PLUGIN_DST" ]; then
    rm -rf "$PLUGIN_DST"
    echo "plugin removed: $PLUGIN_DST"
fi

# 2. Remove ws-ckpt config from ~/.hermes/config.yaml
HERMES_CONFIG="${HERMES_CONFIG_PATH:-${HERMES_HOME%/}/config.yaml}"
if [ -f "$HERMES_CONFIG" ]; then
    python3 - "$HERMES_CONFIG" <<'PYEOF' && echo "ws-ckpt config removed from $HERMES_CONFIG"
import os
import re
import stat
import sys
import tempfile

PLUGINS_KEY_RE = re.compile(
    r"""^(?:plugins|"plugins"|'plugins')[ \t]*:(?:[ \t]*(#.*))?$"""
)
ENABLED_KEY_RE = re.compile(
    r"""^([ \t]*)(enabled|"enabled"|'enabled')[ \t]*:(.*)$"""
)
WS_CKPT_KEY_RE = re.compile(
    r"""^[ \t]*(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')[ \t]*:(?:[ \t]|$|#|\{|\[)"""
)
ENABLED_ITEM_RE = re.compile(
    r"""^[ \t]*-[ \t]+(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')[ \t]*(?:#.*)?$"""
)
FLOW_LIST_RE = re.compile(r"""^([ \t]*)\[(.*)\]([ \t]*(?:#.*)?)$""")


def _split_eol(line):
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _unquote_flow_item(token):
    s = token.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _clean_flow_list(inner):
    items = []
    buf = []
    quote = ""
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote:
            buf.append(ch)
            if quote == '"' and ch == "\\" and i + 1 < len(inner):
                i += 1
                buf.append(inner[i])
            elif ch == quote:
                quote = ""
        else:
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch in ("[", "]", "{", "}"):
                return None
            elif ch == ",":
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    if quote:
        return None
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    non_empty = [item for item in items if item]
    kept = [item for item in non_empty if _unquote_flow_item(item) != "ws-ckpt"]
    return kept, len(kept) != len(non_empty)


def _replace_mapping_header_value(line, empty_value):
    body, eol = _split_eol(line)
    colon = body.index(":")
    after = body[colon + 1:]
    comment_match = re.match(r"^([ \t]*)(#.*)$", after)
    if comment_match:
        return f"{body[:colon + 1]} {empty_value} {comment_match.group(2)}{eol}"
    return f"{body[:colon + 1]} {empty_value}{eol}"


def _clean_config_text(original):
    lines = original.splitlines(keepends=True)
    out = []

    in_plugins = False
    plugins_indent = -1
    plugins_header_idx = -1
    plugins_child_indent = None
    plugins_has_kept_content = False
    plugins_removed_any = False

    mode = "normal"  # "normal" | "skip_ws_ckpt" | "in_enabled"
    skip_indent = -1
    skip_trivia = []

    enabled_indent = -1
    enabled_header = ""
    enabled_lines = []
    enabled_kept_item = False
    enabled_removed_any = False

    def flush_skip_ws_ckpt():
        nonlocal mode, skip_indent, skip_trivia
        out.extend(skip_trivia)
        skip_trivia = []
        skip_indent = -1
        mode = "normal"

    def flush_enabled():
        nonlocal mode, enabled_indent, enabled_header, enabled_lines
        nonlocal enabled_kept_item, enabled_removed_any, plugins_has_kept_content
        if enabled_removed_any and not enabled_kept_item:
            out.append(_replace_mapping_header_value(enabled_header, "[]"))
        else:
            out.append(enabled_header)
        out.extend(enabled_lines)
        plugins_has_kept_content = True
        enabled_header = ""
        enabled_lines = []
        enabled_indent = -1
        enabled_kept_item = False
        enabled_removed_any = False
        mode = "normal"

    def flush_plugins():
        nonlocal in_plugins, plugins_indent, plugins_header_idx
        nonlocal plugins_child_indent, plugins_has_kept_content, plugins_removed_any
        if mode == "skip_ws_ckpt":
            flush_skip_ws_ckpt()
        elif mode == "in_enabled":
            flush_enabled()
        if plugins_removed_any and not plugins_has_kept_content and plugins_header_idx >= 0:
            out[plugins_header_idx] = _replace_mapping_header_value(
                out[plugins_header_idx], "{}"
            )
        in_plugins = False
        plugins_indent = -1
        plugins_header_idx = -1
        plugins_child_indent = None
        plugins_has_kept_content = False
        plugins_removed_any = False

    for line in lines:
        body, eol = _split_eol(line)
        stripped = body.strip()
        is_blank = stripped == ""
        is_comment = stripped.startswith("#")
        indent = len(body) - len(body.lstrip(" \t")) if not is_blank else 0

        if not in_plugins:
            if not is_blank and not is_comment and indent == 0 and PLUGINS_KEY_RE.match(body):
                in_plugins = True
                plugins_indent = 0
                plugins_header_idx = len(out)
                plugins_child_indent = None
                plugins_has_kept_content = False
                plugins_removed_any = False
            out.append(line)
            continue

        # Blank and comment-only lines never terminate YAML blocks.
        if is_blank or is_comment:
            if mode == "skip_ws_ckpt":
                if is_blank or indent <= skip_indent:
                    skip_trivia.append(line)
            elif mode == "in_enabled":
                enabled_lines.append(line)
            else:
                out.append(line)
            continue

        # Non-comment content at or above plugins: indent exits the plugins block.
        if indent <= plugins_indent:
            flush_plugins()
            if indent == 0 and PLUGINS_KEY_RE.match(body):
                in_plugins = True
                plugins_indent = 0
                plugins_header_idx = len(out)
            out.append(line)
            continue

        if mode == "skip_ws_ckpt":
            if indent > skip_indent:
                skip_trivia = [t for t in skip_trivia if t.strip()]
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
                else:
                    enabled_kept_item = True
                    enabled_lines.append(line)
                continue
            flush_enabled()

        if plugins_child_indent is None:
            plugins_child_indent = indent

        if indent == plugins_child_indent:
            if WS_CKPT_KEY_RE.match(body):
                mode = "skip_ws_ckpt"
                skip_indent = indent
                skip_trivia = []
                plugins_removed_any = True
                continue

            em = ENABLED_KEY_RE.match(body)
            if em:
                indent_str, key_tok, rest = em.group(1), em.group(2), em.group(3)
                rest_stripped = rest.strip()
                if rest_stripped == "" or rest_stripped.startswith("#"):
                    mode = "in_enabled"
                    enabled_indent = indent
                    enabled_header = line
                    enabled_lines = []
                    enabled_kept_item = False
                    enabled_removed_any = False
                    continue
                fm = FLOW_LIST_RE.match(rest)
                if fm:
                    cleaned = _clean_flow_list(fm.group(2))
                    if cleaned is not None:
                        kept, removed = cleaned
                        if removed:
                            plugins_removed_any = True
                            out.append(
                                f"{indent_str}{key_tok}:{fm.group(1)}"
                                f"[{', '.join(kept)}]{fm.group(3)}{eol}"
                            )
                            plugins_has_kept_content = True
                            continue

        plugins_has_kept_content = True
        out.append(line)

    if in_plugins:
        flush_plugins()

    return "".join(out)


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
        fd, staging = tempfile.mkstemp(
            dir=target_dir,
            prefix=f".{os.path.basename(target)}.",
            suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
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
        os.replace(staging, target)
        staging = None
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


path = sys.argv[1]
with open(path, "r", encoding="utf-8") as f:
    original = f.read()

cleaned = _clean_config_text(original)
if cleaned != original:
    _write_atomic_preserving_mode(path, cleaned)
PYEOF
fi

# 3. Remove skill if exists
if [ -d "$SKILL_DST" ]; then
    rm -rf "$SKILL_DST"
    echo "skill removed: $SKILL_DST"
fi
