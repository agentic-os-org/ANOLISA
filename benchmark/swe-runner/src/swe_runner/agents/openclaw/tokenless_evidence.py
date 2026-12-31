# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tokenless evidence collection for OpenClaw runs.

The filesystem and trace probes live in :mod:`evidence_probes`; what stays here is
the part specific to tokenless, namely the ``rtk`` interception signals and the
stdout markers the plugin prints.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote_from_bytes

from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts
from swe_runner.agents.openclaw.evidence_probes import (
    dir_probe,
    file_probe,
    plugin_config_probe,
    plugin_trajectory_probe,
    read_json_file,
    read_session_jsonl,
    safe_int,
    safe_is_file,
    session_message_role,
    string_bool,
    write_evidence_json,
)
from swe_runner.common.path_validation import resolve_io_path
from swe_runner.run.io.artifacts import RunArtifacts

logger = logging.getLogger(__name__)

_TOKENLESS_PLUGIN_ID = "tokenless"
_TOKENLESS_MARKERS = (
    "[tokenless]",
    "[tokenless:",
    "tokenless:",
)
# Per-call markers. With verbose on, the current plugin prints ``rewrote <tool>`` and
# ``post-tool optimized <tool>``, and the binary reports a PostTool call that saved
# nothing as ``compression did not reduce size``; that line proves the hook ran too.
# The ``rewrite: <cmd> -> <cmd>`` and response-compression forms of earlier releases
# stay recognised for old logs.
_RTK_REWRITE_MARKERS = ("[tokenless:rtk] rewrote ", "[tokenless:rtk] rewrite:")
_RESPONSE_COMPRESSION_MARKERS = (
    "[tokenless:post-tool] optimized ",
    "tokenless: compression did not reduce size",
    "tokenless: response compression",
    "[tokenless:response",
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_MAX_SAMPLE_LINE_CHARS = 500
# OpenClaw bounds both the stored frame and its original UTF-8 payload.
_MAX_EVENT_BYTES = 4 * 1024 * 1024
_SHELL_PREFIX_KEYWORDS = frozenset({"!", "{", "if", "then", "elif", "else", "do", "while", "until"})
_ENV_VALUE_SHORT_OPTIONS = frozenset({"u", "C", "S", "a"})
_ENV_VALUE_LONG_OPTIONS = frozenset({"--unset", "--chdir", "--split-string", "--argv0"})
_HEREDOC_DELIMITER_BREAK_CHARS = frozenset({" ", "\t", "\r", "\n", ";", "&", "|", "(", ")", "<", ">"})
_MAX_PARSE_DEPTH = 64


@dataclass(frozen=True)
class _PendingHeredoc:
    delimiter: str
    strip_tabs: bool
    quoted: bool


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text).replace("\r", "")


def _extract_exec_command(arguments: object) -> str | None:
    if isinstance(arguments, str):
        stripped = arguments.strip().lstrip("\ufeff")
        if not stripped:
            return None
        try:
            arguments = json.loads(stripped)
        except (ValueError, RecursionError):
            return None
    if not isinstance(arguments, dict):
        return None
    command = arguments.get("command")
    return command if isinstance(command, str) else None


def _is_env_assignment(token: str) -> bool:
    if "=" not in token or token.startswith("="):
        return False
    name, _ = token.split("=", 1)
    return name.isidentifier()


def _command_basename(token: str) -> str | None:
    if not token or token.endswith(("/", "\\")):
        return None
    slash = max(token.rfind("/"), token.rfind("\\"))
    return token[slash + 1 :] if slash >= 0 else token


def _is_env_executable(name: str) -> bool:
    return name == "env" or name.lower() == "env.exe"


def _is_rtk_executable(name: str) -> bool:
    return name == "rtk" or name.lower() == "rtk.exe"


def _is_tokenless_executable(name: str) -> bool:
    return name == "tokenless" or name.lower() == "tokenless.exe"


def _skip_env_wrapper(tokens: list[str], idx: int) -> int:
    """Advance past ``env`` plus its options and environment assignments."""
    idx += 1
    while idx < len(tokens):
        token = tokens[idx]
        if token == "--":
            return idx + 1
        if token == "-":
            idx += 1
            continue
        if token in _ENV_VALUE_LONG_OPTIONS:
            idx += 2
            continue
        if token.startswith("--"):
            idx += 1
            continue
        if token.startswith("-") and len(token) > 1:
            option_chars = token[1:]
            value_idx = next((pos for pos, ch in enumerate(option_chars) if ch in _ENV_VALUE_SHORT_OPTIONS), None)
            if value_idx is not None and value_idx == len(option_chars) - 1:
                idx += 2
            else:
                idx += 1
            continue
        if _is_env_assignment(token):
            idx += 1
            continue
        break
    return idx


def _consume_single_quoted(command: str, start: int) -> int:
    """Return the index right after a single-quoted span starting at ``start``."""
    end = command.find("'", start + 1)
    return len(command) if end == -1 else end + 1


def _consume_ansi_c_quoted(command: str, start: int) -> int:
    """Return the index right after a ``$'...'`` span starting at ``start``."""
    i = start + 2
    length = len(command)
    while i < length:
        ch = command[i]
        if ch == "\\":
            i += 2 if i + 1 < length else 1
            continue
        if ch == "'":
            return i + 1
        i += 1
    return length


def _parse_heredoc_spec(command: str, start: int) -> tuple[_PendingHeredoc | None, int]:
    """Parse ``<<`` / ``<<-`` plus its delimiter word starting at ``start``."""
    length = len(command)
    strip_tabs = start + 2 < length and command[start + 2] == "-"
    pos = start + 3 if strip_tabs else start + 2

    while pos < length:
        if command[pos] in (" ", "\t"):
            pos += 1
            continue
        if command[pos] == "\\" and pos + 1 < length and command[pos + 1] == "\n":
            pos += 2
            continue
        break

    delim_chars: list[str] = []
    quoted = False
    saw_token = False

    while pos < length:
        ch = command[pos]
        if ch in _HEREDOC_DELIMITER_BREAK_CHARS:
            break
        if ch == "\\":
            if pos + 1 < length and command[pos + 1] == "\n":
                pos += 2
                continue
            saw_token = True
            quoted = True
            if pos + 1 < length:
                delim_chars.append(command[pos + 1])
                pos += 2
            else:
                pos += 1
            continue
        saw_token = True
        if ch == "'":
            quoted = True
            pos += 1
            while pos < length and command[pos] != "'":
                delim_chars.append(command[pos])
                pos += 1
            if pos < length:
                pos += 1
            continue
        if ch == '"':
            quoted = True
            pos += 1
            while pos < length and command[pos] != '"':
                if command[pos] == "\\" and pos + 1 < length:
                    nxt = command[pos + 1]
                    if nxt == "\n":
                        pos += 2
                        continue
                    if nxt in ('"', "\\", "$", "`"):
                        delim_chars.append(nxt)
                        pos += 2
                        continue
                delim_chars.append(command[pos])
                pos += 1
            if pos < length:
                pos += 1
            continue
        delim_chars.append(ch)
        pos += 1

    if not saw_token:
        return None, pos
    return _PendingHeredoc(delimiter="".join(delim_chars), strip_tabs=strip_tabs, quoted=quoted), pos


def _consume_backtick(
    command: str,
    start: int,
    *,
    in_double: bool,
    segments: list[str],
    depth: int,
) -> int:
    """Consume a backtick command substitution starting at ``start``."""
    length = len(command)
    i = start + 1
    inner: list[str] = []
    escapable = ("$", "`", "\\", '"') if in_double else ("$", "`", "\\")
    closed = False

    while i < length:
        ch = command[i]
        if ch == "\\":
            if i + 1 < length:
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                if nxt in escapable:
                    inner.append(nxt)
                    i += 2
                    continue
            inner.append("\\")
            i += 1
            continue
        if ch == "`":
            closed = True
            i += 1
            break
        inner.append(ch)
        i += 1

    if closed and inner and depth < _MAX_PARSE_DEPTH:
        _scan_shell_segments("".join(inner), 0, stop_on_rparen=False, segments=segments, depth=depth + 1)
    return i


def _consume_double_quoted(
    command: str,
    start: int,
    *,
    segments: list[str],
    depth: int,
) -> tuple[str, int]:
    """Consume a double-quoted string starting at ``start``, extracting nested expansions."""
    length = len(command)
    i = start + 1
    out: list[str] = ['"']
    inner_segments: list[str] = []
    closed = False

    while i < length:
        ch = command[i]
        if ch == "\\":
            if i + 1 < length:
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                out.append("\\")
                out.append(nxt)
                i += 2
                continue
            out.append("\\")
            i += 1
            break
        if ch == '"':
            out.append('"')
            closed = True
            i += 1
            break
        if ch == "$" and i + 1 < length and command[i + 1] == "(":
            i = _consume_dollar_paren(command, i, segments=inner_segments, depth=depth + 1)
            out.append("_")
            continue
        if ch == "`":
            i = _consume_backtick(command, i, in_double=True, segments=inner_segments, depth=depth + 1)
            out.append("_")
            continue
        out.append(ch)
        i += 1

    if closed:
        segments.extend(inner_segments)
    return "".join(out), i


def _try_consume_arithmetic(
    command: str,
    start: int,
    *,
    segments: list[str],
    depth: int,
    prefix_len: int = 3,
) -> int | None:
    """Consume ``$((...))`` or ``((...))`` arithmetic if closed with ``))``; return ``None`` otherwise."""
    length = len(command)
    i = start + prefix_len
    paren_depth = 1
    arith_segments: list[str] = []

    while i < length:
        ch = command[i]
        if ch == "\\":
            i += 2 if i + 1 < length else 1
            continue
        if ch == "'":
            i = _consume_single_quoted(command, i)
            continue
        if ch == '"':
            _, i = _consume_double_quoted(command, i, segments=arith_segments, depth=depth + 1)
            continue
        if ch == "$" and i + 1 < length and command[i + 1] == "(":
            i = _consume_dollar_paren(command, i, segments=arith_segments, depth=depth + 1)
            continue
        if ch == "`":
            i = _consume_backtick(command, i, in_double=False, segments=arith_segments, depth=depth + 1)
            continue
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth -= 1
            if paren_depth == 0:
                if i + 1 < length and command[i + 1] == ")":
                    segments.extend(arith_segments)
                    return i + 2
                return None
            i += 1
            continue
        i += 1
    return None


def _consume_dollar_paren(
    command: str,
    start: int,
    *,
    segments: list[str],
    depth: int,
) -> int:
    """Consume ``$(...)`` or ``$((...))`` starting at ``start``."""
    length = len(command)
    if depth >= _MAX_PARSE_DEPTH:
        return length
    if start + 2 < length and command[start + 2] == "(":
        arith_end = _try_consume_arithmetic(command, start, segments=segments, depth=depth)
        if arith_end is not None:
            return arith_end

    inner_segments: list[str] = []
    end_idx, closed = _scan_shell_segments(
        command,
        start + 2,
        stop_on_rparen=True,
        segments=inner_segments,
        depth=depth + 1,
    )
    if closed:
        segments.extend(inner_segments)
    return end_idx


def _scan_unquoted_heredoc_body(body: str, *, segments: list[str], depth: int) -> None:
    """Extract only command substitutions from an unquoted heredoc body."""
    if depth >= _MAX_PARSE_DEPTH:
        return
    length = len(body)
    i = 0
    while i < length:
        ch = body[i]
        if ch == "\\":
            if i + 1 < length and body[i + 1] in ("$", "`", "\\", "\n"):
                i += 2
            else:
                i += 1
            continue
        if ch == "$" and i + 1 < length and body[i + 1] == "(":
            i = _consume_dollar_paren(body, i, segments=segments, depth=depth + 1)
            continue
        if ch == "`":
            i = _consume_backtick(body, i, in_double=False, segments=segments, depth=depth + 1)
            continue
        i += 1


def _consume_heredoc_body(
    command: str,
    start: int,
    spec: _PendingHeredoc,
    *,
    segments: list[str],
    depth: int,
) -> int:
    """Consume one heredoc body starting at ``start`` until its closing delimiter line."""
    length = len(command)
    i = start
    body_chunks: list[str] = []

    while i < length:
        nl = command.find("\n", i)
        line_end = nl if nl != -1 else length
        raw_line = command[i:line_end]
        i = nl + 1 if nl != -1 else length

        line_no_cr = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        candidate = line_no_cr.lstrip("\t") if spec.strip_tabs else line_no_cr
        if candidate == spec.delimiter:
            break
        if not spec.quoted:
            body_chunks.append(raw_line)
            if nl != -1:
                body_chunks.append("\n")

    if not spec.quoted and body_chunks:
        _scan_unquoted_heredoc_body("".join(body_chunks), segments=segments, depth=depth + 1)
    return i


def _consume_array_literal(
    command: str,
    start: int,
    *,
    segments: list[str],
    depth: int,
) -> int:
    """Consume a bash array assignment ``(...)`` starting at ``start``."""
    length = len(command)
    i = start + 1
    paren_depth = 1
    at_word_start = True
    inner_segments: list[str] = []

    while i < length and paren_depth > 0:
        ch = command[i]
        if ch == "\\":
            i += 2 if i + 1 < length else 1
            at_word_start = False
            continue
        if ch == "'":
            i = _consume_single_quoted(command, i)
            at_word_start = False
            continue
        if ch == '"':
            _, i = _consume_double_quoted(command, i, segments=inner_segments, depth=depth + 1)
            at_word_start = False
            continue
        if ch == "$" and i + 1 < length and command[i + 1] == "'":
            i = _consume_ansi_c_quoted(command, i)
            at_word_start = False
            continue
        if ch == "$" and i + 1 < length and command[i + 1] == "(":
            i = _consume_dollar_paren(command, i, segments=inner_segments, depth=depth + 1)
            at_word_start = False
            continue
        if ch == "`":
            i = _consume_backtick(command, i, in_double=False, segments=inner_segments, depth=depth + 1)
            at_word_start = False
            continue
        if ch == "#" and at_word_start:
            while i < length and command[i] != "\n":
                i += 1
            continue
        if ch == "(":
            paren_depth += 1
            at_word_start = True
            i += 1
            continue
        if ch == ")":
            paren_depth -= 1
            at_word_start = False
            i += 1
            continue
        at_word_start = ch in (" ", "\t", "\r", "\n")
        i += 1
    if paren_depth == 0:
        segments.extend(inner_segments)
    return i


def _scan_shell_segments(
    command: str,
    start: int,
    *,
    stop_on_rparen: bool,
    segments: list[str],
    depth: int,
    pending_heredocs: list[_PendingHeredoc] | None = None,
) -> tuple[int, bool]:
    """Scan POSIX shell command text into executable simple-command segments."""
    if depth >= _MAX_PARSE_DEPTH:
        return len(command), False

    current: list[str] = []
    at_word_start = True
    heredocs = pending_heredocs if pending_heredocs is not None else []
    i = start
    length = len(command)

    def _flush() -> None:
        segment = "".join(current).strip()
        if segment:
            segments.append(segment)
        current.clear()

    while i < length:
        ch = command[i]
        if ch == "\\":
            if i + 1 < length and command[i + 1] == "\n":
                i += 2
                continue
            current.append(ch)
            if i + 1 < length:
                current.append(command[i + 1])
                i += 2
            else:
                i += 1
            at_word_start = False
            continue
        if ch == "'":
            end_idx = _consume_single_quoted(command, i)
            current.append(command[i:end_idx])
            i = end_idx
            at_word_start = False
            continue
        if ch == '"':
            chunk, i = _consume_double_quoted(command, i, segments=segments, depth=depth)
            current.append(chunk)
            at_word_start = False
            continue
        if ch == "$" and i + 1 < length and command[i + 1] == "'":
            i = _consume_ansi_c_quoted(command, i)
            current.append("_")
            at_word_start = False
            continue
        if ch == "$" and i + 1 < length and command[i + 1] == "(":
            i = _consume_dollar_paren(command, i, segments=segments, depth=depth)
            current.append("_")
            at_word_start = False
            continue
        if ch == "`":
            i = _consume_backtick(command, i, in_double=False, segments=segments, depth=depth)
            current.append("_")
            at_word_start = False
            continue
        if ch == "#" and at_word_start:
            while i < length and command[i] != "\n":
                i += 1
            continue
        if ch == "<" and i + 1 < length and command[i + 1] == "<":
            if i + 2 < length and command[i + 2] == "<":
                current.append("<<<")
                i += 3
                at_word_start = True
                continue
            spec, i = _parse_heredoc_spec(command, i)
            if spec is not None:
                heredocs.append(spec)
            current.append(" ")
            at_word_start = True
            continue
        if ch == "\n":
            _flush()
            at_word_start = True
            i += 1
            if heredocs:
                queued = list(heredocs)
                heredocs.clear()
                for spec in queued:
                    i = _consume_heredoc_body(command, i, spec, segments=segments, depth=depth)
            continue
        if ch == ";":
            _flush()
            at_word_start = True
            i += 1
            continue
        if ch == ")":
            _flush()
            at_word_start = True
            i += 1
            if stop_on_rparen:
                return i, True
            continue
        if ch == "(":
            if current and current[-1] == "=":
                i = _consume_array_literal(command, i, segments=segments, depth=depth)
                current.append("()")
                at_word_start = False
                continue
            if current and current[-1] in ("<", ">"):
                inner_segments: list[str] = []
                end_idx, closed = _scan_shell_segments(
                    command,
                    i + 1,
                    stop_on_rparen=True,
                    segments=inner_segments,
                    depth=depth + 1,
                )
                if closed:
                    segments.extend(inner_segments)
                current.append("_")
                i = end_idx
                at_word_start = False
                continue
            if at_word_start:
                if i + 1 < length and command[i + 1] == "(":
                    arith_end = _try_consume_arithmetic(
                        command, i, segments=segments, depth=depth, prefix_len=2
                    )
                    if arith_end is not None:
                        _flush()
                        i = arith_end
                        at_word_start = True
                        continue
                _flush()
                i, _ = _scan_shell_segments(
                    command,
                    i + 1,
                    stop_on_rparen=True,
                    segments=segments,
                    depth=depth + 1,
                    pending_heredocs=heredocs,
                )
                at_word_start = True
                continue
        if ch == "|":
            _flush()
            i += 2 if i + 1 < length and command[i + 1] in ("|", "&") else 1
            at_word_start = True
            continue
        if ch == "&":
            prev_char = current[-1] if current else ""
            next_char = command[i + 1] if i + 1 < length else ""
            if prev_char in (">", "<") or next_char == ">":
                current.append(ch)
                at_word_start = False
                i += 1
                continue
            _flush()
            i += 2 if next_char == "&" else 1
            at_word_start = True
            continue
        if ch in (" ", "\t", "\r"):
            current.append(ch)
            at_word_start = True
            i += 1
            continue

        current.append(ch)
        at_word_start = False
        i += 1

    _flush()
    return i, False


def _split_shell_segments(command: str) -> list[str]:
    """Split a POSIX shell command into executable simple-command segments."""
    segments: list[str] = []
    _scan_shell_segments(command, 0, stop_on_rparen=False, segments=segments, depth=0)
    return segments


def _skip_time_options(tokens: list[str], idx: int) -> int:
    """Skip the single ``-p`` and optional ``--`` accepted by the ``time`` keyword."""
    if idx < len(tokens) and tokens[idx] == "-p":
        idx += 1
    if idx < len(tokens) and tokens[idx] == "--":
        idx += 1
    return idx


def _skip_command_prefix(tokens: list[str], idx: int) -> int:
    """Advance past shell reserved words that can precede a simple command."""
    while idx < len(tokens):
        token = tokens[idx]
        if token == "time":
            idx = _skip_time_options(tokens, idx + 1)
            continue
        if token == "function":
            # ``function name [()] compound-command``: the body follows the name.
            idx += 2
            continue
        if token in _SHELL_PREFIX_KEYWORDS:
            idx += 1
            continue
        break
    return idx


def _segment_invokes_rtk(segment: str) -> bool:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        tokens = segment.split()

    idx = _skip_command_prefix(tokens, 0)

    while idx < len(tokens):
        token = tokens[idx]
        if _is_env_assignment(token):
            idx += 1
            continue
        base = _command_basename(token)
        if base is not None and _is_env_executable(base):
            idx = _skip_env_wrapper(tokens, idx)
            continue
        break

    if idx >= len(tokens):
        return False

    base = _command_basename(tokens[idx])
    if base is None:
        return False
    if _is_rtk_executable(base):
        return True
    if _is_tokenless_executable(base):
        return idx + 1 < len(tokens) and tokens[idx + 1] == "rtk"
    return False


def _is_rtk_command(command: str) -> bool:
    """Return whether any shell command segment invokes RTK directly or via ``tokenless rtk``."""
    return any(_segment_invokes_rtk(segment) for segment in _split_shell_segments(command))


def _first_present_id(item: dict[str, Any], primary: str, alias: str) -> object:
    if primary in item and item[primary] is not None:
        return item[primary]
    return item.get(alias)


def _matches_optional_id(actual: object, expected: str | None) -> bool:
    expected_normalized = expected.strip() if isinstance(expected, str) else ""
    if not expected_normalized or actual is None:
        return True
    if not isinstance(actual, str):
        return False
    normalized = actual.strip()
    return not normalized or normalized == expected_normalized


def _decode_sqlite_text(raw: bytes) -> str | bytes:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def _quote_sqlite_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _unpack_sqlite_event(frame: object, size: object) -> bytes | None:
    if not isinstance(frame, bytes) or not 0 < len(frame) <= _MAX_EVENT_BYTES:
        return None
    if type(size) is not int or not 0 < size <= _MAX_EVENT_BYTES:
        return None
    try:
        from compression import zstd
    except ImportError:
        return None

    try:
        options = {zstd.DecompressionParameter.window_log_max: _MAX_EVENT_BYTES.bit_length() - 1}
        decoder = zstd.ZstdDecompressor(options=options)
        raw = decoder.decompress(frame, max_length=size + 1)
    except zstd.ZstdError:
        return None
    if not isinstance(raw, bytes) or len(raw) != size or not decoder.eof or decoder.unused_data:
        return None
    return raw


def _read_sqlite_session_events(
    store: Path,
    *,
    session_id: str,
    agent_id: str | None = None,
    instance_id: str | None = None,
) -> tuple[list[dict[str, Any]], bool] | None:
    try:
        uri = f"file:{quote_from_bytes(bytes(store))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.text_factory = _decode_sqlite_text
            # table_info omits generated identity columns.
            columns = connection.execute("SELECT * FROM transcript_events LIMIT 0").description or ()
            col_lookup = {column[0].lower(): column[0] for column in columns}
            has_event_json = "event_json" in col_lookup
            has_event_zstd = "event_zstd" in col_lookup
            if "session_id" not in col_lookup or not (has_event_json or has_event_zstd):
                return None

            event_json_expr = _quote_sqlite_ident(col_lookup["event_json"]) if has_event_json else "NULL"
            # Prefer plain JSON. Return an empty blob for invalid frames so they
            # fail validation without copying an oversized value into Python.
            packed_expr = "NULL"
            size_expr = "NULL"
            if has_event_zstd:
                zstd_col = _quote_sqlite_ident(col_lookup["event_zstd"])
                skip_packed = (
                    f"{event_json_expr} IS NOT NULL OR {zstd_col} IS NULL"
                    if has_event_json
                    else f"{zstd_col} IS NULL"
                )
                packed_expr = (
                    f"CASE WHEN {skip_packed} THEN NULL "
                    f"WHEN typeof({zstd_col}) = 'blob' AND length({zstd_col}) <= {_MAX_EVENT_BYTES} "
                    f"THEN {zstd_col} ELSE X'' END"
                )
                if "event_utf8_bytes" in col_lookup:
                    size_col = _quote_sqlite_ident(col_lookup["event_utf8_bytes"])
                    size_expr = f"CASE WHEN typeof({size_col}) = 'integer' THEN {size_col} ELSE NULL END"

            extra_cols = [col for col in ("agent_id", "instance_id") if col in col_lookup]
            select_exprs = [
                event_json_expr,
                packed_expr,
                size_expr,
                *(_quote_sqlite_ident(col_lookup[col]) for col in extra_cols),
            ]
            order_expr = _quote_sqlite_ident(col_lookup["seq"]) if "seq" in col_lookup else "rowid"
            quoted_select = ", ".join(select_exprs)
            session_col = _quote_sqlite_ident(col_lookup["session_id"])
            # Match the exact transcript ID even with numeric affinity or
            # a case-insensitive collation on the store's session column.
            query = (
                f"SELECT {quoted_select} FROM transcript_events "
                f"WHERE typeof({session_col}) = 'text' AND {session_col} COLLATE BINARY = ? ORDER BY {order_expr}"
            )
            records = connection.execute(query, (session_id,)).fetchall()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None

    if not records:
        return None

    extra_index = {name: idx for idx, name in enumerate(extra_cols, start=3)}
    matched_items: list[dict[str, Any]] = []
    partial = False
    for record in records:
        row_agent = record[extra_index["agent_id"]] if "agent_id" in extra_index else None
        row_instance = record[extra_index["instance_id"]] if "instance_id" in extra_index else None
        if not _matches_optional_id(row_agent, agent_id) or not _matches_optional_id(row_instance, instance_id):
            continue

        raw_event, frame, size = record[0], record[1], record[2]
        if frame is not None:
            raw_event = _unpack_sqlite_event(frame, size)
            if raw_event is None:
                partial = True
                continue
        try:
            if isinstance(raw_event, (bytes, bytearray, memoryview)):
                raw_event = bytes(raw_event).decode("utf-8-sig")
            elif isinstance(raw_event, str):
                raw_event = raw_event.removeprefix("\ufeff")
            item = json.loads(raw_event)
        except (ValueError, TypeError, RecursionError):
            partial = True
            continue
        if not isinstance(item, dict):
            partial = True
            continue

        ev_session = _first_present_id(item, "session_id", "sessionId")
        if not _matches_optional_id(ev_session, session_id):
            continue
        ev_agent = _first_present_id(item, "agent_id", "agentId")
        ev_instance = _first_present_id(item, "instance_id", "instanceId")
        if not _matches_optional_id(ev_agent, agent_id) or not _matches_optional_id(ev_instance, instance_id):
            continue
        matched_items.append(item)

    if not matched_items:
        return ([], True) if partial else None
    return matched_items, partial


def _accumulate_session_items(summary: dict[str, object], items: Iterable[dict[str, Any]]) -> None:
    line_count = 0
    tool_call_count = 0
    exec_tool_call_count = 0
    tool_result_count = 0
    rtk_command_count = 0
    sample_exec_commands: list[str] = []

    for item in items:
        line_count += 1
        message = item.get("message")
        if not isinstance(message, dict):
            continue
        role = session_message_role(item, message)
        if role == "toolResult":
            tool_result_count += 1
        if role != "assistant":
            continue

        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "toolCall":
                continue
            tool_call_count += 1
            if part.get("name") != "exec":
                continue
            exec_tool_call_count += 1
            command = _extract_exec_command(part.get("arguments"))
            if command is not None:
                if _is_rtk_command(command):
                    rtk_command_count += 1
                if len(sample_exec_commands) < 3:
                    sample_exec_commands.append(command[:_MAX_SAMPLE_LINE_CHARS])

    summary.update(
        line_count=line_count,
        tool_call_count=tool_call_count,
        exec_tool_call_count=exec_tool_call_count,
        tool_result_count=tool_result_count,
        rtk_command_count=rtk_command_count,
        sample_exec_commands=sample_exec_commands,
    )


def _summarize_session_jsonl(
    path: Path | None,
    *,
    store: Path | None = None,
    session_id: str | None = None,
    agent_id: str | None = None,
    instance_id: str | None = None,
) -> dict[str, object]:
    jsonl_result = read_session_jsonl(path, session_id=session_id, agent_id=agent_id, instance_id=instance_id)
    summary: dict[str, object] = {
        "path": str(path) if path is not None else None,
        "exists": jsonl_result.exists,
        "observation_status": "unobservable",
        "line_count": 0,
        "tool_call_count": 0,
        "exec_tool_call_count": 0,
        "tool_result_count": 0,
        "rtk_command_count": 0,
        "sample_exec_commands": [],
    }
    if jsonl_result.status in ("clean", "partial"):
        summary["source"] = "jsonl"
        summary["observation_status"] = "observed" if jsonl_result.status == "clean" else "partial"
        _accumulate_session_items(summary, jsonl_result.items)
        return summary

    normalized_session = (session_id or "").strip()
    if store is not None and normalized_session and safe_is_file(store):
        sqlite_result = _read_sqlite_session_events(
            store,
            session_id=normalized_session,
            agent_id=agent_id,
            instance_id=instance_id,
        )
        if sqlite_result is not None:
            matched_items, sqlite_partial = sqlite_result
            summary.update(
                path=str(store),
                exists=True,
                source="sqlite",
                observation_status="partial" if sqlite_partial else "observed",
            )
            _accumulate_session_items(summary, matched_items)
    return summary


def _raw_output_tokenless_summary(raw_output: str | None) -> dict[str, object]:
    raw_text = raw_output if isinstance(raw_output, str) else ""
    cleaned_lines = [_strip_ansi(line) for line in raw_text.splitlines()]
    cleaned_text = "\n".join(cleaned_lines)
    marker_lines = [line for line in cleaned_lines if any(marker in line for marker in _TOKENLESS_MARKERS)]
    rtk_rewrite_lines = [line for line in cleaned_lines if any(marker in line for marker in _RTK_REWRITE_MARKERS)]
    response_compression_lines = [
        line for line in cleaned_lines if any(marker in line for marker in _RESPONSE_COMPRESSION_MARKERS)
    ]
    return {
        "plugin_registered": "[tokenless] OpenClaw plugin registered" in cleaned_text,
        "rtk_rewrite": bool(rtk_rewrite_lines),
        "response_compression": bool(response_compression_lines),
        "marker_line_count": len(marker_lines),
        "sample_marker_lines": [line[:_MAX_SAMPLE_LINE_CHARS] for line in marker_lines[:5]],
        "sample_rtk_rewrite_lines": [line[:_MAX_SAMPLE_LINE_CHARS] for line in rtk_rewrite_lines[:3]],
        "sample_response_compression_lines": [line[:_MAX_SAMPLE_LINE_CHARS] for line in response_compression_lines[:3]],
    }


def write_tokenless_evidence(
    *,
    output_dir: Path | str,
    instance_id: str,
    metadata: dict[str, str],
    raw_output: str,
) -> dict[str, str]:
    """Write tokenless activation evidence and return OpenClaw metadata updates."""
    resolved_output_dir = resolve_io_path(output_dir, label="output_dir")
    run_artifacts = RunArtifacts.from_metadata(metadata)
    openclaw_artifacts = OpenClawArtifacts.from_metadata(metadata)
    config_path = openclaw_artifacts.config_file_path
    agent_id = run_artifacts.agent_id
    session_id = (run_artifacts.session_id or "").strip()
    session_file = openclaw_artifacts.session_file(agent_id, session_id)
    store = openclaw_artifacts.agent_sqlite_store(agent_id)
    trajectory_file = openclaw_artifacts.trajectory_file(agent_id, session_id)
    plugin_extension_dir = openclaw_artifacts.plugin_extension_dir(_TOKENLESS_PLUGIN_ID)
    injection_manifest = openclaw_artifacts.workspace_path(".runner", "tokenless", "injection.json")
    tokenless_binary = openclaw_artifacts.workspace_path(".runner", "tokenless", "bin", "tokenless")

    config = plugin_config_probe(config_path, _TOKENLESS_PLUGIN_ID)
    plugin_extension = dir_probe(plugin_extension_dir)
    injected = {"tokenless": file_probe(tokenless_binary)}
    raw = _raw_output_tokenless_summary(raw_output)
    session = _summarize_session_jsonl(
        session_file,
        store=store,
        session_id=session_id,
        agent_id=agent_id,
        instance_id=instance_id,
    )
    trajectory = plugin_trajectory_probe(trajectory_file, _TOKENLESS_PLUGIN_ID)

    sandbox_binaries_present = bool(injected["tokenless"]["exists"])
    profile_extension_present = bool(
        plugin_extension["exists"] and (plugin_extension["manifest_exists"] or plugin_extension["package_exists"])
    )
    config_enabled = config.get("entry_enabled") is True
    plugin_loaded = bool(
        raw["plugin_registered"] or trajectory.get("status") == "loaded" or trajectory.get("imported") is True
    )
    hook_seen = bool(raw["rtk_rewrite"] or raw["response_compression"] or safe_int(session.get("rtk_command_count")))
    exec_tool_calls = safe_int(session.get("exec_tool_call_count"))
    strong = bool(
        config_enabled and sandbox_binaries_present and profile_extension_present and plugin_loaded and hook_seen
    )

    evidence = {
        # v2 dropped the redundant ``tokenless_`` prefix from the trajectory and config
        # blocks when those probes became plugin-agnostic; ``plugin_id`` already scopes them.
        "schema_version": 2,
        "instance_id": instance_id,
        "plugin_id": _TOKENLESS_PLUGIN_ID,
        "strong": strong,
        "reasons": {
            "config_enabled": config_enabled,
            "sandbox_binaries_present": sandbox_binaries_present,
            "profile_extension_present": profile_extension_present,
            "plugin_loaded": plugin_loaded,
            "hook_seen": hook_seen,
            "exec_tool_calls": exec_tool_calls,
        },
        "config": config,
        "profile_extension": plugin_extension,
        "injected_binaries": injected,
        "injection_manifest": read_json_file(injection_manifest),
        "raw_output": raw,
        "session": session,
        "trajectory": trajectory,
    }

    evidence_path = write_evidence_json(resolved_output_dir, "openclaw-tokenless-evidence", instance_id, evidence)

    logger.info(
        "OPENCLAW_TOKENLESS_EVIDENCE instance=%s strong=%s plugin_loaded=%s hook_seen=%s exec_calls=%s file=%s",
        instance_id,
        strong,
        plugin_loaded,
        hook_seen,
        exec_tool_calls,
        evidence_path,
    )

    return {
        "openclaw_tokenless_evidence_path": str(evidence_path) if evidence_path is not None else "",
        "openclaw_tokenless_evidence_strong": string_bool(strong),
        "openclaw_tokenless_plugin_loaded": string_bool(plugin_loaded),
        "openclaw_tokenless_hook_seen": string_bool(hook_seen),
        "openclaw_tokenless_exec_tool_calls": str(exec_tool_calls),
    }
