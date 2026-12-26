#!/bin/bash

set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-}"
HERMES_SKILLS_DIR="${HERMES_SKILLS_DIR:-${HERMES_HOME%/}/skills}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
PLUGIN_DST="${HERMES_HOME%/}/plugins/ws-ckpt"
SKILL_DST="${HERMES_SKILLS_DIR%/}/ws-ckpt"

if [ -z "$HERMES_BIN" ]; then
    HERMES_BIN="$(PATH="${PATH:+$PATH:}${HOME:+$HOME/.local/bin:}${HERMES_HOME%/}/bin:/usr/local/bin" command -v hermes 2>/dev/null || true)"
fi

HERMES_CONFIG="${HERMES_CONFIG_PATH:-${HERMES_HOME%/}/config.yaml}"

if [ "$DRY_RUN" = "1" ]; then
    if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
        echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} timeout --kill-after=5s 30s $HERMES_BIN plugins disable ws-ckpt"
    else
        echo "DRY-RUN: hermes CLI not found; skip CLI disable"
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

# 1. Clean ~/.hermes/config.yaml before deleting plugin/skill files so failures abort cleanly.
if [ -f "$HERMES_CONFIG" ]; then
    config_rc=0
    python3 - "$HERMES_CONFIG" <<'PYEOF' || config_rc=$?
from contextlib import suppress
import errno, os, re, signal, stat, sys, tempfile

PLUGINS_RE = re.compile(r"""^(?:plugins|"plugins"|'plugins')[ \t]*:(?:([ \t]+)(.*)|[ \t]*)$""")
ENABLED_RE = re.compile(r"""^([ \t]*)(enabled|"enabled"|'enabled')[ \t]*:(?:([ \t]+.*)|[ \t]*)$""")
WS_CKPT_RE = re.compile(r"""^[ \t]*(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')[ \t]*:(?:([ \t]+)(.*)|[ \t]*)$""")
ENABLED_ITEM_RE = re.compile(r"""^[ \t]*-[ \t]+(?:ws-ckpt|"ws-ckpt"|'ws-ckpt')(?:[ \t]+#.*|[ \t]*)$""")
BLOCK_SCALAR_START_RE = re.compile(r"""^[|>][+-]?[1-9]?[+-]?(?:[ \t]|$)""")
BLOCK_SCALAR_END_RE = re.compile(r"""(?:^|[:\-?][ \t]+)(?:(?:&|!)[^\s,\[\]{}:]+[ \t]+)*[|>][+-]?[1-9]?[+-]?$""")
DOC_MARKER_RE = re.compile(r"""^(?:---|\.\.\.)(?:[ \t]|$)""")
ANCHOR_ALIAS_RE = re.compile(r"""(?:^|[\s,\[\{:?\-])(?:&|\*)[^\s,\[\]{}:]+""")
MERGE_KEY_RE = re.compile(r"""^[ \t]*(?:<<[ \t]*:(?:[ \t]|$)|(?:"<<"|'<<')[ \t]*:)""")
FLOW_MERGE_KEY_RE = re.compile(r"""(?:^|[\s,{])(?:<<|"<<"|'<<')[ \t]*:""")
FLOW_TAG_RE = re.compile(r"""(?:^|[\s,])!""")
WS_CKPT_MENTION_RE = re.compile(r"""(?:^|[\s,\[\{:,'"])ws-ckpt(?:$|[\s,\[\}\]:,'"])""")
XATTR_UNSUPPORTED_ERRNOS = tuple(
    e for e in (getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None)) if e is not None
)
XATTR_MISSING_ERRNOS = tuple(
    e
    for e in (getattr(errno, "ENODATA", None), getattr(errno, "ENOATTR", None), getattr(errno, "ENOENT", None))
    if e is not None
)
XATTR_ABSENT_ERRNOS = XATTR_UNSUPPORTED_ERRNOS + XATTR_MISSING_ERRNOS


class CleanupError(Exception):
    pass


class _TerminatedBySignal(BaseException):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _fail(reason):
    raise CleanupError(f"{reason}; original file was left unchanged. Please remove ws-ckpt entries manually.")


def _scan_line(text, split_commas=False):
    """Strip inline '#' comments/quotes and check single-line flow balance."""
    unquoted, items, stack, quote = [], [], [], ""
    start = i = 0
    n = cut = len(text)
    bad_flow, opened, closed = False, -1, -1
    while i < n:
        ch = text[i]
        if quote:
            if (quote == '"' and ch == "\\") or (quote == "'" and ch == "'" and i + 1 < n and text[i + 1] == "'"):
                i += 2
                continue
            if ch == quote:
                quote = ""
                unquoted.append(" ")
        elif not split_commas and ch == "#" and (i == 0 or text[i - 1] in (" ", "\t")):
            cut = i
            break
        elif ch in ("'", '"') and (i == 0 or text[i - 1] in (" ", "\t", "{", "[", ",", ":", "?")):
            quote = ch
        else:
            if split_commas and ch == ",":
                items.append(text[start:i].strip())
                start = i + 1
            elif ch in ("{", "["):
                opened = i if opened < 0 else opened
                stack.append("}" if ch == "{" else "]")
            elif ch in ("}", "]"):
                if not stack or stack[-1] != ch:
                    bad_flow = True
                else:
                    stack.pop()
                    closed = i if (not stack and closed < 0) else closed
            unquoted.append(ch)
        i += 1
    if split_commas:
        return items + [text[start:cut].strip()]
    balanced = not bad_flow and not stack
    single_outer = balanced and opened >= 0 and closed >= 0 and text[closed + 1:cut].strip() == ""
    return text[:cut].strip(), "".join(unquoted).strip(), bool(quote), balanced, single_outer


def _clean_flow_list(rest):
    stripped = rest.lstrip(" \t")
    if not stripped.startswith("["):
        return None
    lead_ws = rest[: len(rest) - len(stripped)]
    code, unquoted, unclosed, _, single_outer = _scan_line(stripped)
    if unclosed or not code.endswith("]") or not single_outer or any(c in unquoted[1:-1] for c in "[]{}"):
        _fail("multi-line, nested, or malformed flow list in plugins.enabled is not supported")
    if FLOW_TAG_RE.search(unquoted[1:-1]):
        _fail("tagged entry in plugins.enabled is not supported")
    kept, removed = [], False
    for item in (it for it in _scan_line(code[1:-1], split_commas=True) if it):
        unq = item[1:-1] if len(item) >= 2 and item[0] == item[-1] and item[0] in ("'", '"') else item
        if unq == "ws-ckpt":
            removed = True
        elif WS_CKPT_MENTION_RE.search(item) and ANCHOR_ALIAS_RE.search(_scan_line(item)[1]):
            _fail("anchored ws-ckpt entry in plugins.enabled is not supported")
        else:
            kept.append(item)
    if removed and ANCHOR_ALIAS_RE.search(unquoted):
        _fail("anchored or aliased entry in plugins.enabled is not supported")
    return lead_ws, kept, stripped[len(code):], removed


def _replace_header(line, empty_value):
    body = line.rstrip("\r\n")
    eol, colon = line[len(body):], body.index(":")
    m = re.match(r"^([ \t]+)(#.*)$", body[colon + 1:])
    return f"{body[:colon + 1]} {empty_value}{(' ' + m.group(2)) if m else ''}{eol}"


def _block_scalar_parent_indent(body, indent):
    pos, n, saw_dash = indent, len(body), False
    while pos < n and body[pos] == "-" and (pos + 1 == n or body[pos + 1] in (" ", "\t")):
        saw_dash = True
        pos += 1
        while pos < n and body[pos] in (" ", "\t"):
            pos += 1
    if saw_dash and pos < n and not body[pos:].startswith(("|", ">")):
        return pos
    return indent


def _advance_outer_state(body, quote, flow_stack):
    """Advance quote and flow-collection state for a non-block-scalar line outside plugins:."""
    unquoted, i, n = [], 0, len(body)
    at_node_start, just_closed_quote, bad_flow = True, False, False
    while i < n:
        ch = body[i]
        if quote:
            if (quote == '"' and ch == "\\") or (quote == "'" and ch == "'" and i + 1 < n and body[i + 1] == "'"):
                i += 2
                continue
            if ch == quote:
                quote, just_closed_quote, at_node_start = "", True, False
                unquoted.append(" ")
            i += 1
            continue
        if ch in (" ", "\t"):
            unquoted.append(ch)
            i += 1
            continue
        if ch == "#" and (i == 0 or body[i - 1] in (" ", "\t")):
            break
        if ch in ("'", '"') and at_node_start:
            quote, at_node_start, just_closed_quote = ch, False, False
            i += 1
            continue
        if ch in ("&", "!") and at_node_start:
            j = i + 1
            while j < n and body[j] not in (" ", "\t", ",", "]", "}", "{", "["):
                j += 1
            unquoted.append(body[i:j])
            i = j
            continue
        if ch in ("{", "[") and (at_node_start or flow_stack):
            flow_stack.append("}" if ch == "{" else "]")
            at_node_start, just_closed_quote = True, False
            unquoted.append(ch)
            i += 1
            continue
        if ch in ("}", "]") and (flow_stack or at_node_start):
            if not flow_stack or flow_stack[-1] != ch:
                bad_flow = True
            else:
                flow_stack.pop()
            at_node_start, just_closed_quote = False, False
            unquoted.append(ch)
            i += 1
            continue
        if flow_stack and ch in (",", ":", "?"):
            at_node_start, just_closed_quote = True, False
        elif not flow_stack and ch == ":" and (just_closed_quote or i + 1 == n or body[i + 1] in (" ", "\t")):
            at_node_start, just_closed_quote = True, False
        elif not flow_stack and at_node_start and ch in ("-", "?") and (i + 1 == n or body[i + 1] in (" ", "\t")):
            at_node_start, just_closed_quote = True, False
        else:
            at_node_start, just_closed_quote = False, False
        unquoted.append(ch)
        i += 1
    return quote, bad_flow, "".join(unquoted).strip()


def _verify_with_pyyaml(original, cleaned):
    try:
        import yaml
    except ImportError:
        return
    try:
        before = yaml.safe_load(original)
    except yaml.YAMLError as exc:
        if cleaned != original:
            if isinstance(exc, yaml.constructor.ConstructorError):
                try:
                    yaml.compose(cleaned)
                except yaml.YAMLError as exc2:
                    _fail(f"cleaned config failed YAML validation ({exc2})")
            else:
                _fail(f"original config.yaml is not valid YAML ({exc})")
        return
    try:
        after = yaml.safe_load(cleaned)
    except yaml.YAMLError as exc:
        _fail(f"cleaned config.yaml failed YAML validation ({exc})")
    if isinstance(before, dict) and isinstance(before.get("plugins"), dict):
        p = dict(before["plugins"])
        p.pop("ws-ckpt", None)
        if isinstance(p.get("enabled"), list):
            p["enabled"] = [x for x in p["enabled"] if not (type(x) is str and x == "ws-ckpt")]
        if after != {**before, "plugins": p}:
            _fail("config.yaml contains YAML structures whose semantics cannot be preserved automatically")
    elif after != before:
        _fail("config.yaml contains YAML structures whose semantics cannot be preserved automatically")


def _clean_config_text(original):
    if not WS_CKPT_MENTION_RE.search(original):
        return original
    lines = original.splitlines(keepends=True)
    saw_content = saw_doc_end = False
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if DOC_MARKER_RE.match(raw):
            if raw.startswith("---") and (saw_content or saw_doc_end):
                _fail("multi-document YAML config is not supported")
            saw_doc_end = saw_doc_end or raw.startswith("...")
        elif saw_doc_end:
            _fail("multi-document YAML config is not supported")
        else:
            saw_content = True

    out, mode = [], "normal"
    seen_plugins = in_plugins = p_kept = p_removed = seen_enabled = seen_ws_ckpt = False
    p_hdr, p_indent, sib_block_indent = -1, None, -1
    top_quote, top_flow_stack, top_flow_bad, top_block_indent = "", [], False, -1
    skip_indent, skip_children, skip_trivia = -1, True, []
    en_indent, en_item_indent, en_hdr, en_lines, en_kept, en_removed = -1, None, "", [], False, False

    def flush(exit_plugins=False):
        nonlocal mode, skip_indent, skip_children, skip_trivia
        nonlocal en_indent, en_item_indent, en_hdr, en_lines, en_kept, en_removed
        nonlocal in_plugins, p_hdr, p_indent, sib_block_indent, p_kept, p_removed
        if mode == "skip_ws_ckpt":
            out.extend(skip_trivia)
            skip_indent, skip_children, skip_trivia = -1, True, []
        elif mode == "in_enabled":
            out.append(_replace_header(en_hdr, "[]") if (en_removed and not en_kept) else en_hdr)
            out.extend(en_lines)
            p_kept = True
            en_indent, en_item_indent, en_hdr, en_lines, en_kept, en_removed = -1, None, "", [], False, False
        mode = "normal"
        if exit_plugins:
            if p_removed and not p_kept and p_hdr >= 0:
                out[p_hdr] = _replace_header(out[p_hdr], "{}")
            in_plugins, p_hdr, p_indent, sib_block_indent, p_kept, p_removed = False, -1, None, -1, False, False

    for line in lines:
        body = line.rstrip("\r\n")
        eol, stripped = line[len(body):], body.strip()
        is_blank, is_comment = stripped == "", stripped.startswith("#")
        indent = len(body) - len(body.lstrip(" \t")) if not is_blank else 0

        if in_plugins and not is_blank and not is_comment and indent == 0:
            flush(exit_plugins=True)

        if not in_plugins:
            if top_quote:
                if not is_blank:
                    top_quote, bad, outer_u = _advance_outer_state(body, top_quote, top_flow_stack)
                    top_flow_bad = top_flow_bad or bad
                    if not top_quote and not top_flow_stack and BLOCK_SCALAR_END_RE.search(outer_u):
                        top_block_indent = _block_scalar_parent_indent(body, indent)
                out.append(line)
                continue
            if is_blank or is_comment:
                if is_comment and top_block_indent >= 0 and indent <= top_block_indent:
                    top_block_indent = -1
                out.append(line)
                continue
            if top_block_indent >= 0:
                if indent > top_block_indent:
                    out.append(line)
                    continue
                top_block_indent = -1
            if not top_flow_stack and indent == 0:
                pm = PLUGINS_RE.match(body)
                if pm:
                    if seen_plugins:
                        _fail("duplicate top-level plugins: key is not supported")
                    seen_plugins = True
                    rc, ru, rq, _, single_outer = _scan_line(pm.group(2) or "")
                    if rc == "":
                        in_plugins, p_hdr, p_indent = True, len(out), None
                        p_kept = p_removed = seen_enabled = seen_ws_ckpt = False
                    elif not (
                        rc.lower() in ("{}", "null", "~")
                        or (
                            not rq
                            and rc.startswith("{")
                            and single_outer
                            and not WS_CKPT_MENTION_RE.search(rc)
                            and not FLOW_MERGE_KEY_RE.search(rc)
                            and not ANCHOR_ALIAS_RE.search(ru)
                        )
                    ):
                        _fail("unsupported plugins: syntax (flow mapping, merge key, anchor, or tag)")
                    out.append(line)
                    continue
            top_quote, bad, outer_u = _advance_outer_state(body, top_quote, top_flow_stack)
            top_flow_bad = top_flow_bad or bad
            if not top_quote and not top_flow_stack and BLOCK_SCALAR_END_RE.search(outer_u):
                top_block_indent = _block_scalar_parent_indent(body, indent)
            out.append(line)
            continue

        if is_blank or is_comment:
            if mode == "skip_ws_ckpt" and (is_blank or indent <= skip_indent):
                skip_trivia.append(line)
            elif mode == "in_enabled":
                en_lines.append(line)
            elif mode == "normal":
                if is_comment and sib_block_indent >= 0 and indent <= sib_block_indent:
                    sib_block_indent = -1
                out.append(line)
            continue

        if "\t" in body[:indent]:
            _fail("tab indentation under plugins: is not supported")

        if mode == "skip_ws_ckpt":
            if indent > skip_indent:
                cc, cu, cq, bal, _ = _scan_line(body)
                if (not skip_children or cq or not bal or ANCHOR_ALIAS_RE.search(cu)
                        or MERGE_KEY_RE.match(body) or cc.startswith("?") or BLOCK_SCALAR_END_RE.search(cu)):
                    _fail("unsupported YAML syntax inside plugins.ws-ckpt")
                skip_trivia = [t for t in skip_trivia if t.strip()]
                continue
            if indent == skip_indent and (stripped == "-" or stripped.startswith(("- ", "-\t"))):
                _fail("sequence value directly under plugins.ws-ckpt is not supported")
            flush()

        if mode == "in_enabled":
            if indent > en_indent or (indent == en_indent and (stripped == "-" or stripped.startswith(("- ", "-\t")))):
                if en_item_indent is None:
                    en_item_indent = indent
                if indent != en_item_indent or not (stripped == "-" or stripped.startswith(("- ", "-\t"))):
                    _fail("unsupported multi-line or nested entry in plugins.enabled")
                if ENABLED_ITEM_RE.match(body):
                    en_removed = p_removed = True
                else:
                    item_rest = stripped[1:]
                    if not item_rest.strip():
                        _fail("unsupported multi-line entry in plugins.enabled")
                    ic, iu, iq, bal, _ = _scan_line(item_rest)
                    if (
                        iq
                        or not bal
                        or BLOCK_SCALAR_START_RE.match(ic)
                        or ic.startswith(("!", "?", "{", "["))
                        or ic == "-"
                        or ic.startswith(("- ", "-\t"))
                        or ANCHOR_ALIAS_RE.search(iu)
                        or WS_CKPT_MENTION_RE.search(ic)
                    ):
                        _fail("unsupported ws-ckpt, complex, or block-scalar entry in plugins.enabled")
                    en_kept = True
                    en_lines.append(line)
                continue
            flush()

        if sib_block_indent >= 0:
            if indent > sib_block_indent:
                p_kept = True
                out.append(line)
                continue
            sib_block_indent = -1

        p_indent = indent if p_indent is None else p_indent
        if indent == p_indent:
            if stripped == "?" or stripped.startswith(("? ", "?\t")):
                _fail("explicit complex key under plugins: is not supported")
            if MERGE_KEY_RE.match(body):
                _fail("merge key (<<) under plugins: is not supported")
            wm = WS_CKPT_RE.match(body)
            if wm:
                if seen_ws_ckpt:
                    _fail("duplicate plugins.ws-ckpt key is not supported")
                seen_ws_ckpt = True
                rc, ru, rq, bal, single_outer = _scan_line(wm.group(2) or "")
                if (rq or not bal or ANCHOR_ALIAS_RE.search(ru) or rc.startswith(("!", "?", "|", ">"))
                        or (rc.startswith(("{", "[")) and not single_outer)
                        or (rc and rc[0] in ("'", '"') and ru != "")):
                    _fail("unsupported plugins.ws-ckpt syntax (multi-line flow/quote, anchor/alias, tag, or block scalar)")
                mode, skip_indent, skip_children, skip_trivia, p_removed = "skip_ws_ckpt", indent, (rc == ""), [], True
                continue
            em = ENABLED_RE.match(body)
            if em:
                if seen_enabled:
                    _fail("duplicate plugins.enabled key is not supported")
                seen_enabled = True
                indent_str, key_tok, rest = em.group(1), em.group(2), em.group(3) or ""
                rc, ru, rq, _, _ = _scan_line(rest)
                if rq or ANCHOR_ALIAS_RE.search(ru) or rc.startswith(("!", "?")):
                    _fail("anchored, aliased, or complex plugins.enabled is not supported")
                if rc == "":
                    mode, en_indent, en_item_indent, en_hdr, en_lines, en_kept, en_removed = (
                        "in_enabled", indent, None, line, [], False, False
                    )
                    continue
                flow = _clean_flow_list(rest)
                if flow is not None and flow[3]:
                    p_removed = p_kept = True
                    out.append(f"{indent_str}{key_tok}:{flow[0]}[{', '.join(flow[1])}]{flow[2]}{eol}")
                    continue

        _, su, sq, sbal, _ = _scan_line(body)
        if sq or not sbal:
            _fail("unsupported multi-line flow or quoted value under plugins:")
        if BLOCK_SCALAR_END_RE.search(su):
            sib_block_indent = _block_scalar_parent_indent(body, indent)
        p_kept = True
        out.append(line)

    if in_plugins:
        flush(exit_plugins=True)
    if top_quote or top_flow_stack or top_flow_bad:
        _fail("unclosed or unbalanced quoted scalar or flow collection in config.yaml")
    cleaned = "".join(out)
    _verify_with_pyyaml(original, cleaned)
    return cleaned


def _get_xattr_opt(target_or_fd, name, target_label):
    if not hasattr(os, "getxattr"):
        return None
    try:
        return os.getxattr(target_or_fd, name)
    except OSError as exc:
        if exc.errno in XATTR_ABSENT_ERRNOS:
            return None
        _fail(f"cannot inspect extended attribute {name!r} for {target_label}: {exc.strerror or exc}")


def _preserve_metadata(target, orig_stat, tmp_fd):
    tmp_stat = os.fstat(tmp_fd)
    if (tmp_stat.st_uid, tmp_stat.st_gid) != (orig_stat.st_uid, orig_stat.st_gid):
        try:
            os.fchown(tmp_fd, orig_stat.st_uid, orig_stat.st_gid)
        except OSError as exc:
            _fail(
                f"cannot preserve ownership ({orig_stat.st_uid}:{orig_stat.st_gid}) on {target}: "
                f"{exc.strerror or exc}"
            )

    xattrs, xattrs_supported = [], False
    if hasattr(os, "listxattr"):
        try:
            names = os.listxattr(target)
            xattrs_supported = True
        except OSError as exc:
            if exc.errno not in XATTR_UNSUPPORTED_ERRNOS:
                _fail(f"cannot read extended attributes from {target}: {exc.strerror or exc}")
            names = []
        for name in names:
            try:
                xattrs.append((name, os.getxattr(target, name)))
            except OSError as exc:
                _fail(f"cannot read extended attribute {name!r} from {target}: {exc.strerror or exc}")

    def _apply_xattr(name, val):
        if _get_xattr_opt(tmp_fd, name, target) == val:
            return
        try:
            os.setxattr(tmp_fd, name, val)
        except OSError as exc:
            _fail(f"cannot preserve extended attribute {name!r} on {target}: {exc.strerror or exc}")

    # Copy non-ACL xattrs before fchmod (user.* requires write permission for non-root owners).
    acl_attrs = []
    for name, val in xattrs:
        if name in ("system.posix_acl_access", b"system.posix_acl_access"):
            acl_attrs.append((name, val))
        else:
            _apply_xattr(name, val)

    # Clear any directory-default ACL inherited by the new staging inode if original had none.
    if (
        xattrs_supported
        and not acl_attrs
        and hasattr(os, "removexattr")
        and _get_xattr_opt(tmp_fd, "system.posix_acl_access", target) is not None
    ):
        try:
            os.removexattr(tmp_fd, "system.posix_acl_access")
        except OSError as exc:
            if exc.errno not in XATTR_MISSING_ERRNOS:
                _fail(f"cannot clear inherited ACL on {target}: {exc.strerror or exc}")

    keep_mode = stat.S_IMODE(orig_stat.st_mode)
    try:
        os.fchmod(tmp_fd, keep_mode)
    except OSError as exc:
        _fail(f"cannot preserve permissions ({oct(keep_mode)}) on {target}: {exc.strerror or exc}")

    # Restore POSIX ACLs after fchmod so fchmod does not overwrite the ACL mask.
    for name, val in acl_attrs:
        _apply_xattr(name, val)

    final_stat = os.fstat(tmp_fd)
    if (
        final_stat.st_uid != orig_stat.st_uid
        or final_stat.st_gid != orig_stat.st_gid
        or stat.S_IMODE(final_stat.st_mode) != keep_mode
    ):
        _fail(f"cannot verify preserved ownership/permissions on {target}")


def _write_atomic(path, content):
    target = os.path.realpath(path) if os.path.islink(path) and os.path.exists(path) else path
    target_dir = os.path.dirname(target) or "."
    orig_stat = os.stat(target)
    staging = None
    prev_handlers = {}

    def _on_signal(signum, _frame):
        for sig in prev_handlers:
            signal.signal(sig, signal.SIG_IGN)
        raise _TerminatedBySignal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        prev = signal.getsignal(sig)
        if prev != signal.SIG_IGN:
            prev_handlers[sig] = prev
            signal.signal(sig, _on_signal)

    try:
        try:
            handle = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", dir=target_dir,
                prefix=f".{os.path.basename(target)}.", suffix=".tmp", delete=False,
            )
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                _fail(
                    f"cannot atomically update {target}: parent directory {target_dir} is not writable "
                    f"({exc.strerror or exc}). Grant write permission to {target_dir} and re-run uninstall"
                )
            raise CleanupError(f"cannot create temporary file in {target_dir} for {target}: {exc}") from exc
        staging = handle.name
        with handle:
            handle.write(content)
            handle.flush()
            _preserve_metadata(target, orig_stat, handle.fileno())
            os.fsync(handle.fileno())
        os.replace(staging, target)
        staging = None
    finally:
        if staging is not None:
            with suppress(OSError):
                os.unlink(staging)
        for sig, prev in prev_handlers.items():
            signal.signal(sig, prev)


def main():
    path = sys.argv[1]
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            original = f.read()
        cleaned = _clean_config_text(original)
        if cleaned != original:
            _write_atomic(path, cleaned)
            print(f"ws-ckpt config removed from {path}")
    except _TerminatedBySignal as exc:
        sys.exit(128 + exc.signum)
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
