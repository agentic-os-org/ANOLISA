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

"""OpenClaw session JSONL trace reconstruction."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shlex
import stat
import unicodedata
from collections import Counter
from collections.abc import Generator, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any, TextIO

from swe_runner.common.dataset_registry import expand_home_path
from swe_runner.trace_extraction.helpers import ExtractionError, extract_issue_id, ns_to_iso, parse_recorded_time
from swe_runner.trace_extraction.token_counting import count_tokens

logger = logging.getLogger(__name__)

DEFAULT_OPENCLAW_PROFILES_DIR = Path("output/run/openclaw-profiles")

_LEGACY_BREAK = re.compile(r"[\v\f\x1c-\x1e\x85\u2028\u2029]")
_DECODER = json.JSONDecoder()
_NS_FIELDS = ("timestamp_ns", "timestampNs", "created_at_ns", "createdAtNs")
_TIME_FIELDS = (*_NS_FIELDS, "timestamp", "created_at", "createdAt", "time")
_TOKEN_ALIASES = {
    "input_tokens": ("input", "input_tokens", "prompt_tokens", "prompt"),
    "output_tokens": ("output", "output_tokens", "completion_tokens", "completion"),
    "cache_read_tokens": ("cacheRead", "cache_read", "cache_read_tokens", "cached_tokens"),
    "cache_write_tokens": ("cacheWrite", "cache_write", "cache_write_tokens"),
    "reasoning_tokens": ("reasoningTokens", "reasoning_tokens"),
    "total_tokens": ("totalTokens", "total_tokens", "total"),
}
_COST_ALIASES = ("cost", "estimated_cost", "estimatedCost")
_MEASUREMENT_KEYS = frozenset(_COST_ALIASES).union(*_TOKEN_ALIASES.values())


def _logical_records(physical_line: str) -> Iterable[str]:
    """Recognize legacy record boundaries only outside a complete JSON value."""
    text = physical_line.rstrip("\r\n")
    if not _LEGACY_BREAK.search(text):
        yield text
        return
    start = 0
    while start < len(text):
        boundary = _LEGACY_BREAK.search(text, start)
        if boundary is None:
            yield text[start:]
            return
        # If the separator is quoted string data, a JSON decoder can consume
        # the whole value. Start past it before looking for a real delimiter.
        pos = start
        while pos < len(text) and text[pos] in " \t":
            pos += 1
        try:
            _, end = _DECODER.raw_decode(text, pos)
        except (ValueError, RecursionError):
            end = start
        if end > boundary.start():
            boundary = _LEGACY_BREAK.search(text, end)
            if boundary is None:
                yield text[start:]
                return
        yield text[start:boundary.start()]
        start = boundary.end()


def _unique_session_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject a turn before a repeated role or usage field can replace the first."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field in OpenClaw record")
    return fields


def _records(handle: TextIO, path: Path, *, warn: bool = True) -> Generator[dict[str, Any], None, None]:
    line_number = 0
    for physical_line in handle:
        for raw_line in _logical_records(physical_line):
            line_number += 1
            try:
                line = raw_line.encode("utf-8", errors="surrogateescape").decode("utf-8").strip()
                if not line:
                    continue
                entry = json.loads(line, object_pairs_hook=_unique_session_fields)
            except (ValueError, RecursionError) as exc:
                if warn:
                    logger.warning(
                        "Skipping malformed OpenClaw JSONL line file=%s line=%s error=%s", path, line_number, exc
                    )
                continue
            if isinstance(entry, dict):
                yield entry


def _iter_jsonl(path: Path, *, warn: bool = True) -> Generator[dict[str, Any], None, None]:
    """Stream flat logs directly. Index links, not message bodies, for branched sessions."""
    with path.open("r", encoding="utf-8-sig", errors="surrogateescape") as handle:
        initial = os.fstat(handle.fileno())
        linked = None
        parents: dict[str, str | None] = {}
        leaf: str | None = None
        for entry in _records(handle, path, warn=warn):
            if entry.get("type") == "session":
                # Once links start, replay headers with their surrounding turns.
                # Yielding them here moves even a trailing header before all messages.
                if not linked:
                    yield entry
                continue
            if linked is None:
                linked = "parentId" in entry
            if linked != ("parentId" in entry):
                raise ExtractionError(f"Mixed linked and flat OpenClaw entries in {path}")
            if not linked:
                yield entry
                continue
            key, parent = entry.get("id"), entry["parentId"]
            if not isinstance(key, str) or not key or key in parents:
                raise ExtractionError(f"Missing or duplicate OpenClaw entry ID in {path}")
            # Parents precede children, so the walk below cannot encounter a cycle.
            if parent is not None and (not isinstance(parent, str) or parent not in parents):
                raise ExtractionError(f"Invalid OpenClaw parent in {path}")
            parents[key] = parent
            leaf = key

        if leaf is None:
            return
        active: set[str] = set()
        while leaf is not None:
            active.add(leaf)
            leaf = parents[leaf]
        del parents

        # Reuse the descriptor so a renamed file cannot supply a different suffix.
        handle.seek(0)
        in_history = False
        for entry in _records(handle, path, warn=False):
            if entry.get("type") == "session":
                if in_history:
                    yield entry
                continue
            in_history = True
            key = entry.get("id")
            if isinstance(key, str) and key in active:
                yield entry
        final = os.fstat(handle.fileno())
        if (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            raise ExtractionError(f"OpenClaw session changed during analysis: {path}")


def _message_timestamp_value(entry: dict[str, Any]) -> Any:
    """Return the nested Pi message clock when the key is present."""
    message = _entry_message(entry)
    if "timestamp" not in message:
        return None
    return message.get("timestamp")


def _message_timestamp_text_ns(text: str) -> int:
    """Numeric message clocks are milliseconds; ISO text keeps its precision."""
    if text.isascii() and text.isdigit():
        return int(text) * 1_000_000
    return parse_recorded_time(text)


def _message_timestamp_instant(value: Any) -> int | None:
    """Convert a native Pi message clock to nanoseconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("expected a timestamp, got a boolean")
    if isinstance(value, int):
        if value < 0:
            return None
        instant = value * 1_000_000
    elif isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        fraction, whole = math.modf(value)
        instant = int(whole) * 1_000_000 + round(fraction * 1_000_000)
    elif isinstance(value, str) and value.strip():
        instant = _message_timestamp_text_ns(value.strip())
    else:
        return None
    ns_to_iso(instant)
    return instant


def _message_timestamp_ns(entry: dict[str, Any]) -> int | None:
    """Use message.timestamp only when every envelope clock is unusable."""
    value = _message_timestamp_value(entry)
    try:
        return _message_timestamp_instant(value)
    except (ExtractionError, ValueError, OverflowError) as exc:
        logger.warning(
            "Skipping malformed OpenClaw timestamp field=message.timestamp value=%r error=%s",
            value,
            exc,
        )
        return None


def _timestamp_ns(entry: dict[str, Any]) -> int | None:
    for key in _TIME_FIELDS:
        value = entry.get(key)
        if value is None:
            continue
        try:
            if isinstance(value, bool):
                raise ValueError("expected a timestamp, got a boolean")
            if key in _NS_FIELDS:
                if not isinstance(value, int):
                    continue
                instant = value
            elif isinstance(value, int) and value >= 0:
                instant = parse_recorded_time(str(value))
            elif isinstance(value, str) and value.strip():
                instant = parse_recorded_time(value)
            else:
                continue
            # Even a valid ISO fraction can round past year 9999. Check before
            # this value can displace a usable fallback or affect the window.
            ns_to_iso(instant)
            return instant
        except (ExtractionError, ValueError, OverflowError) as exc:
            logger.warning("Skipping malformed OpenClaw timestamp field=%s value=%r error=%s", key, value, exc)
    return _message_timestamp_ns(entry)


def _entry_role(entry: dict[str, Any]) -> str | None:
    role = entry.get("role")
    if isinstance(role, str) and role.strip():
        return role
    message = _entry_message(entry)
    message_role = message.get("role")
    if isinstance(message_role, str):
        return message_role
    # Reserve None for legacy usage without a role key on either level.
    # Treat a malformed role like a blank one, never as a model turn.
    return "" if "role" in entry or "role" in message else None


def _normalize_part(part: dict[str, Any]) -> dict[str, Any]:
    ptype = part.get("type")
    if ptype == "text":
        content = part.get("content")
        if not isinstance(content, str):
            content = part.get("text")
        return {"type": "text", "content": content if isinstance(content, str) else ""}

    if ptype == "thinking":
        content = part.get("thinking")
        if not isinstance(content, str):
            content = part.get("content")
        return {"type": "reasoning", "content": content if isinstance(content, str) else ""}

    if ptype == "toolCall":
        return {
            "type": "tool_call",
            "id": part.get("id", ""),
            "name": part.get("name", ""),
            "arguments": part.get("arguments", {}),
        }

    return part


def _format_assistant_part(part: dict[str, Any]) -> dict[str, Any]:
    """Normalize an assistant output part for display."""
    ptype = part.get("type", "unknown")
    out = {"type": ptype}
    if ptype in ("text", "reasoning"):
        out["content"] = part.get("content", "")
    elif ptype == "tool_call":
        out["id"] = part.get("id", "")
        out["name"] = part.get("name", "")
        out["arguments"] = part.get("arguments", {})
    else:
        out.update(part)
    return out


def _normalize_parts(parts: list[Any]) -> list[dict[str, Any]]:
    return [_normalize_part(part) for part in parts if isinstance(part, dict)]


def _entry_parts(entry: dict[str, Any]) -> Generator[list[dict[str, Any]], None, None]:
    """Yield alternative representations of one message in priority order."""
    message = _entry_message(entry)
    content = entry.get("content")
    for parts in (entry.get("parts"), message.get("parts"), message.get("content"), content):
        if isinstance(parts, list):
            blocks = _normalize_parts(parts)
            if blocks:
                yield blocks
    for text in (content, entry.get("text"), message.get("content"), message.get("text")):
        if isinstance(text, str) and text:
            yield [{"type": "text", "content": text}]


def _text_from_parts(parts: list[dict[str, Any]]) -> str | None:
    texts = [
        part.get("content") for part in parts if part.get("type") == "text" and isinstance(part.get("content"), str)
    ]
    return "\n".join(text for text in texts if text) or None


def _prompt_text(entry: dict[str, Any]) -> str | None:
    for parts in _entry_parts(entry):
        text = _text_from_parts(parts)
        if text and text.strip():
            return text
    return None


def _entry_message(entry: dict[str, Any]) -> dict[str, Any]:
    message = entry.get("message")
    return message if isinstance(message, dict) else {}


def _entry_value(entry: dict[str, Any], key: str) -> Any:
    message = _entry_message(entry)
    return message.get(key, entry.get(key))


def _tool_response_from_entry(entry: dict[str, Any], parts: list[dict[str, Any]]) -> dict[str, Any]:
    details = _entry_value(entry, "details")
    is_error = _entry_value(entry, "isError")
    response = _text_from_parts(parts)
    if response is None and isinstance(details, dict) and isinstance(details.get("aggregated"), str):
        response = details["aggregated"]

    tool_response: dict[str, Any] = {
        "tool_call_id": _entry_value(entry, "toolCallId") or "",
        "tool_name": _entry_value(entry, "toolName") or "",
        "response": response or "",
    }
    if isinstance(is_error, bool):
        tool_response["is_error"] = is_error
    if isinstance(details, dict):
        tool_response["details"] = details
    return tool_response


def _usage_record(entry: dict[str, Any]) -> dict[str, Any]:
    usage = entry.get("usage")
    return usage if isinstance(usage, dict) else {}


def _entry_usage(entry: dict[str, Any]) -> dict[str, Any]:
    outer = _usage_record(entry)
    # Select a whole record by key presence. Even a single zero counter wins.
    if _MEASUREMENT_KEYS.isdisjoint(outer):
        return _usage_record(_entry_message(entry))
    return outer


def _usage_int(usage: dict[str, Any], *keys: str) -> int:
    for key in keys:
        value = usage.get(key)
        # A negative fraction would otherwise become zero and hide a usable alias.
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        if isinstance(value, float) and math.isfinite(value) and value >= 0:
            return int(value)
    return 0


def _usage_float(usage: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        try:
            number = float(value)
        except OverflowError:
            continue
        if math.isfinite(number):
            return number
    return None


def _normalize_usage(usage: dict[str, Any]) -> dict[str, int | float]:
    normalized: dict[str, int | float] = {}
    for field, aliases in _TOKEN_ALIASES.items():
        if any(key in usage for key in aliases):
            normalized[field] = _usage_int(usage, *aliases)
    cost = _usage_float(usage, *_COST_ALIASES)
    if cost is not None:
        normalized["cost"] = cost
    return normalized


def _entry_model(entry: dict[str, Any], usage: dict[str, Any]) -> str | None:
    # Use the same definition of a usable name as the CSV grouping step.
    for value in (
        entry.get("model"),
        entry.get("modelId"),
        entry.get("runtimeModel"),
        _entry_message(entry).get("model"),
        _usage_record(entry).get("model"),
        usage.get("model"),
    ):
        if isinstance(value, str) and value.strip():
            return value
    return None


def _entry_provider(entry: dict[str, Any], usage: dict[str, Any]) -> str | None:
    for source in (entry, _entry_message(entry), _usage_record(entry), usage):
        value = source.get("provider")
        if isinstance(value, str) and value.strip():
            return value
    return None


def _local_agent_id_from_session_file(path: Path) -> str | None:
    """Return the local OpenClaw agent id from <profile>/agents/<agent>/sessions/<session>.jsonl."""
    if len(path.parents) < 3:
        return None
    if path.parent.name != "sessions":
        return None
    if path.parents[2].name != "agents":
        return None
    agent_id = path.parents[1].name
    return agent_id if agent_id and agent_id != "main" else None


def _tool_call_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [part for part in parts if part.get("type") == "tool_call"]


def _tool_name(value: Any) -> str:
    return value if isinstance(value, str) and value else "__unknown__"


def _session_version(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _summary_responses(path: Path) -> Generator[dict[str, Any], None, None]:
    """Replay only the active branch, without repeating malformed-line warnings."""
    with closing(_iter_jsonl(path, warn=False)) as entries:
        for entry in entries:
            if entry.get("type", "message") == "message" and _entry_role(entry) == "toolResult":
                yield _tool_response_from_entry(entry, next(_entry_parts(entry), []))


def _tool_response_text_metrics(responses: Iterable[dict[str, Any]]) -> dict[str, int]:
    chars = 0
    lines = 0
    tokens = 0
    for response in responses:
        text = response.get("response")
        if not isinstance(text, str):
            continue
        chars += len(text)
        lines += len(text.splitlines()) if text else 0
        tokens += count_tokens(text)
    return {
        "tool_response_chars": chars,
        "tool_response_lines": lines,
        "tool_response_tokens_approx": tokens,
    }


def _is_failed_tool_response(response: dict[str, Any]) -> bool:
    is_error = response.get("is_error")
    if isinstance(is_error, bool) and is_error:
        return True
    details = response.get("details")
    if isinstance(details, dict):
        # A tool can fail before an exit code exists, even with isError false.
        if details.get("status") in ("failed", "error"):
            return True
        # A signal can terminate an exec or a polled process without an exit code.
        if response.get("tool_name") in ("exec", "process"):
            signal = details.get("exitSignal")
            if (isinstance(signal, str) and signal.strip()) or (type(signal) is int and signal > 0):
                return True
        exit_code = details.get("exitCode")
        if type(exit_code) is int:
            return exit_code != 0
    return False


def _attach_tool_responses(step: dict[str, Any], responses: list[dict[str, Any]], metrics: Counter[str]) -> None:
    if responses:
        step.setdefault("tool_responses", []).extend(responses)
    for field in ("tool_response_count", "failed_tool_response_count"):
        step[field] = int(step.get(field, 0)) + metrics[field]


def _reject_argument_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant in exec arguments: {value}")


def _exec_command_from_tool_call(part: dict[str, Any]) -> str | None:
    if part.get("name") != "exec":
        return None
    arguments = part.get("arguments")
    if isinstance(arguments, str):
        # Decode only for metrics. Keep the original arguments in the trace.
        try:
            arguments = json.loads(
                arguments.strip().lstrip("\ufeff"),
                object_pairs_hook=_unique_session_fields,
                parse_constant=_reject_argument_constant,
            )
        except (ValueError, RecursionError):
            return None
    if not isinstance(arguments, dict):
        return None
    for key in ("command", "cmd"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _heredoc_specs(line: str) -> list[tuple[str, bool, slice | None]] | None:
    """Return delimiters, tab handling and the redirection span for literal ``cat`` input."""
    specs: list[tuple[str, bool, slice | None]] = []
    quote: str | None = None
    segment_start = 0
    i = 0
    while i < len(line):
        ch = line[i]
        if quote == "'":
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if quote == '"':
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and (i == 0 or line[i - 1].isspace()):
            break
        if ch == "(":
            i += 1
            segment_start = i
            continue
        if (
            ch in ";&|"
            and not (i > 0 and line[i - 1] in "<>")
            and not (ch == "&" and i + 1 < len(line) and line[i + 1] == ">")
        ):
            i += 2 if i + 1 < len(line) and line[i + 1] == ch else 1
            segment_start = i
            continue
        if line.startswith("<<<", i):
            i += 3
            continue
        if not line.startswith("<<", i):
            i += 1
            continue
        is_cat = bool(re.match(r"^\s*(?:[^\s]*/)?cat(?:\s|$|[<>])", line[segment_start:i]))
        start = i
        strip_tabs = i + 2 < len(line) and line[i + 2] == "-"
        pos = i + 3 if strip_tabs else i + 2
        while pos < len(line) and line[pos] in " \t":
            pos += 1
        delimiter: list[str] = []
        quoted = False
        # Quoting any part of the word makes the entire heredoc literal.
        # Match the terminator after removing quotes, including in <<\EOF.
        while pos < len(line) and line[pos] not in " \t\r\n;&|()<>":
            ch = line[pos]
            pos += 1
            if ch == "\\":
                quoted = True
                if pos >= len(line) or line[pos] in "\r\n":
                    return None
                delimiter.append(line[pos])
                pos += 1
            elif ch in ("'", '"'):
                quoted = True
                while pos < len(line) and line[pos] != ch:
                    if ch == '"' and line[pos] == "\\" and line[pos + 1 : pos + 2] in ("$", "`", '"', "\\"):
                        pos += 1
                    delimiter.append(line[pos])
                    pos += 1
                if pos >= len(line):
                    return None
                pos += 1
            else:
                delimiter.append(ch)
        if not delimiter:
            return None
        redirect = None
        if is_cat and quoted:
            # A direct pipe to a shell turns the literal text back into a script.
            pipe = re.match(r"[ \t]*\|[ \t]*([^\s;&|()<>]+)", line[pos:])
            if pipe is None or os.path.basename(pipe[1]) not in _SHELL_NAMES:
                redirect = slice(start, pos)
        specs.append(("".join(delimiter), strip_tabs, redirect))
        i = max(pos, start + 2)
    return specs or None


def _strip_literal_cat_heredocs(command: str) -> str:
    """Remove complete quoted ``cat`` heredoc bodies from command-metric input."""
    lines = command.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        specs = _heredoc_specs(lines[index])
        if specs is None:
            index += 1
            continue
        body_index = index + 1
        removals: list[tuple[slice, int, int]] = []
        complete = True
        for delimiter, strip_tabs, redirect in specs:
            body_start = body_index
            while body_index < len(lines):
                candidate = lines[body_index].rstrip("\r\n")
                if strip_tabs:
                    candidate = candidate.lstrip("\t")
                if candidate == delimiter:
                    break
                body_index += 1
            else:
                complete = False
                break
            if redirect is not None:
                removals.append((redirect, body_start, body_index + 1))
            body_index += 1
        if not complete or not removals:
            index += 1
            continue
        # A shell -c script may be scanned again after unwrapping. A leftover
        # opener could consume real commands up to a later, reused delimiter.
        header = list(lines[index])
        for redirect, body_start, body_end in removals:
            header[redirect] = " " * (redirect.stop - redirect.start)
            for body_line in range(body_start, body_end):
                lines[body_line] = ""
        lines[index] = "".join(header)
        index += 1
    return "".join(lines)


def _command_scopes(command: str) -> Iterable[str]:
    """Separate substitutions from the surrounding words without evaluating them."""
    if "$(" not in command and "`" not in command:
        yield command
        return

    # Each substitution has its own quoting context. A stack also keeps
    # deeply nested recorded commands off the Python call stack.
    parents: list[tuple[list[str], str | None, str, int]] = []
    parts: list[str] = []
    quote: str | None = None
    closing_token = ""
    depth = 0
    start = 0
    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            if ch == quote:
                quote = None
        elif ch == "\\":
            i += 1
        elif ch == closing_token and not depth and quote is None:
            yield "".join(parts) + command[start:i]
            parts, quote, closing_token, depth = parents.pop()
            start = i + 1
        elif ch == "`" or command.startswith("$(", i):
            parts.extend((command[start:i], "_"))
            parents.append((parts, quote, closing_token, depth))
            closing_token = "`" if ch == "`" else ")"
            if ch == "$":
                i += 1
            start = i + 1
            parts, quote, depth = [], None, 0
        elif quote == '"':
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        i += 1
    # Preserve the existing best-effort handling of incomplete records.
    yield command if parents else "".join(parts) + command[start:]


_MAX_SHELL_UNWRAP_DEPTH = 4
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NICE_NUMERIC_FLAG_RE = re.compile(r"-[+-]?\d+")
_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_SHELL_LONG_VALUE_FLAGS = frozenset({"--rcfile", "--init-file"})
_SHELL_LONG_NONEXEC_FLAGS = frozenset(
    {"--help", "--version", "--dump-strings", "--dump-po-strings", "--pretty-print"}
)
_ENV_BOOL_LONG = frozenset({"--ignore-environment", "--null", "--debug"})
_ENV_VALUE_LONG = frozenset({"--unset", "--chdir", "--split-string", "--argv0"})
_NICE_VALUE_LONG = frozenset({"--adjustment"})
_STDBUF_VALUE_LONG = frozenset({"--input", "--output", "--error"})
_SUDO_BOOL_LONG = frozenset(
    {
        "--askpass",
        "--background",
        "--set-home",
        "--reset-timestamp",
        "--remove-timestamp",
        "--non-interactive",
        "--preserve-groups",
        "--stdin",
        "--bell",
        "--no-update",
    }
)
_SUDO_VALUE_LONG = frozenset(
    {
        "--user",
        "--group",
        "--close-from",
        "--host",
        "--prompt",
        "--role",
        "--type",
        "--other-user",
        "--chdir",
        "--command-timeout",
        "--chroot",
    }
)
_SUDO_OPTIONAL_VALUE_LONG = frozenset({"--preserve-env"})
_TIMEOUT_BOOL_LONG = frozenset({"--foreground", "--preserve-status", "--verbose"})
_TIMEOUT_VALUE_LONG = frozenset({"--kill-after", "--signal"})
_CONDA_RUN_BOOL_LONG = frozenset({"--no-capture-output", "--live-stream", "--dev", "--verbose", "--debug"})
_CONDA_RUN_VALUE_LONG = frozenset({"--name", "--prefix", "--cwd"})
_DOCKER_EXEC_BOOL_LONG = frozenset({"--interactive", "--tty", "--detach", "--privileged"})
_DOCKER_EXEC_VALUE_LONG = frozenset({"--workdir", "--env", "--env-file", "--user", "--detach-keys"})


def _skip_wrapper_options(
    tokens: list[str],
    index: int,
    *,
    bool_short: str = "",
    value_short: str = "",
    bool_long: frozenset[str] = frozenset(),
    value_long: frozenset[str] = frozenset(),
    optional_value_long: frozenset[str] = frozenset(),
    allow_single_dash: bool = False,
    allow_numeric_short: bool = False,
) -> int | None:
    """Advance past transparent wrapper options and optional ``--``."""
    while index < len(tokens):
        tok = tokens[index]
        if tok == "--":
            return index + 1
        if tok == "-":
            if allow_single_dash:
                index += 1
                continue
            return index
        if not tok.startswith("-"):
            return index
        if allow_numeric_short and _NICE_NUMERIC_FLAG_RE.fullmatch(tok):
            index += 1
            continue
        if tok.startswith("--"):
            if tok in bool_long or tok in optional_value_long:
                index += 1
                continue
            if tok in value_long:
                if index + 1 >= len(tokens):
                    return None
                index += 2
                continue
            name, sep, _ = tok.partition("=")
            if sep and (name in value_long or name in optional_value_long):
                index += 1
                continue
            return None
        flags = tok[1:]
        pos = 0
        consumed_next = False
        while pos < len(flags):
            ch = flags[pos]
            if ch in bool_short:
                pos += 1
                continue
            if ch in value_short:
                if pos + 1 == len(flags):
                    if index + 1 >= len(tokens):
                        return None
                    consumed_next = True
                break
            return None
        index += 2 if consumed_next else 1
    return index


def _peel_wrapper_step(tokens: list[str], index: int) -> int | None:
    """Peel one leading transparent wrapper from ``tokens[index:]``, or return ``index``."""
    tok = tokens[index]
    if _ENV_ASSIGNMENT_RE.match(tok):
        return index + 1
    if tok == "command":
        return _skip_wrapper_options(tokens, index + 1, bool_short="p")
    cmd = os.path.basename(tok)
    if cmd == "env":
        return _skip_wrapper_options(
            tokens,
            index + 1,
            bool_short="i0v",
            value_short="uCSa",
            bool_long=_ENV_BOOL_LONG,
            value_long=_ENV_VALUE_LONG,
            allow_single_dash=True,
        )
    if cmd == "nohup":
        return _skip_wrapper_options(tokens, index + 1)
    if cmd == "nice":
        return _skip_wrapper_options(
            tokens,
            index + 1,
            value_short="n",
            value_long=_NICE_VALUE_LONG,
            allow_numeric_short=True,
        )
    if cmd == "stdbuf":
        return _skip_wrapper_options(
            tokens,
            index + 1,
            value_short="ioe",
            value_long=_STDBUF_VALUE_LONG,
        )
    if cmd == "sudo":
        return _skip_wrapper_options(
            tokens,
            index + 1,
            bool_short="AbEHkKnPSBN",
            value_short="ugChprtUDTR",
            bool_long=_SUDO_BOOL_LONG,
            value_long=_SUDO_VALUE_LONG,
            optional_value_long=_SUDO_OPTIONAL_VALUE_LONG,
        )
    if cmd == "timeout":
        next_index = _skip_wrapper_options(
            tokens,
            index + 1,
            bool_short="v",
            value_short="ks",
            bool_long=_TIMEOUT_BOOL_LONG,
            value_long=_TIMEOUT_VALUE_LONG,
        )
        if next_index is None or next_index >= len(tokens):
            return None
        return next_index + 1
    if cmd == "conda" and index + 1 < len(tokens) and tokens[index + 1] == "run":
        return _skip_wrapper_options(
            tokens,
            index + 2,
            bool_short="v",
            value_short="np",
            bool_long=_CONDA_RUN_BOOL_LONG,
            value_long=_CONDA_RUN_VALUE_LONG,
        )
    if cmd == "docker" and index + 1 < len(tokens) and tokens[index + 1] == "exec":
        next_index = _skip_wrapper_options(
            tokens,
            index + 2,
            bool_short="itd",
            value_short="weu",
            bool_long=_DOCKER_EXEC_BOOL_LONG,
            value_long=_DOCKER_EXEC_VALUE_LONG,
        )
        if next_index is None or next_index >= len(tokens):
            return None
        return next_index + 1
    return index


_QUOTED = r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\."""


def _unwrap_command(current: str) -> tuple[str, str | None]:
    """Return the command after transparent wrappers and any shell -c script."""
    try:
        tokens = shlex.split(current)
    except ValueError:
        return current, None

    index = 0
    while index < len(tokens):
        next_index = _peel_wrapper_step(tokens, index)
        if next_index is None or next_index <= index:
            break
        index = next_index

    script = _shell_script(tokens, index)
    if script is not None:
        return current, script
    # env -S can supply the command itself. Preserve the original scan
    # when there is no explicit shell script to inspect.
    if any(re.match(r"-(?:[i0v]*S|-split-string(?:=|$))", arg) for arg in tokens[:index]):
        return current, None
    if index == len(tokens):
        return "", None
    if index:
        # Keep quotes in the suffix so a single argument like 'git diff'
        # cannot turn into two command words.
        words = re.finditer(rf"""(?:{_QUOTED}|[^ \t\r\n'"\\])+""", current, flags=re.DOTALL)
        for position, word in enumerate(words):
            if position == index:
                current = current[word.start():]
                break
    return current, None


def _shell_script(tokens: list[str], index: int) -> str | None:
    if index >= len(tokens) or os.path.basename(tokens[index]) not in _SHELL_NAMES:
        return None

    i = index + 1
    saw_c = False
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--", "-"):
            i += 1
            break
        if tok.startswith("--"):
            if tok in _SHELL_LONG_NONEXEC_FLAGS:
                return None
            if tok in _SHELL_LONG_VALUE_FLAGS:
                if i + 1 >= len(tokens):
                    return None
                i += 2
                continue
            name, sep, _ = tok.partition("=")
            if sep and name in _SHELL_LONG_VALUE_FLAGS:
                i += 1
                continue
            i += 1
            continue
        if len(tok) >= 2 and tok[0] in ("-", "+") and tok[1:].isascii() and tok[1:].isalpha():
            flags = tok[1:]
            if tok[0] == "-":
                if "D" in flags:
                    return None
                if "c" in flags:
                    saw_c = True
            arg_count = sum(1 for ch in flags if ch in ("o", "O"))
            if i + arg_count >= len(tokens):
                return None
            i += 1 + arg_count
            continue
        break

    if not saw_c or i >= len(tokens):
        return None
    return tokens[i]


def _matches_command(command: str, pattern: str, *, _depth: int = 0) -> bool:
    # A comment starts at a word boundary. Consume quotes and escapes
    # first so a literal hash cannot hide a later command on the line.
    quoted = _QUOTED
    if "#" in command:
        parameter = r"\$\{[^{}]*\}"
        words = rf"""(?:{quoted}|{parameter}|[^ \t\n;&|()<>'"\\])+"""
        command = re.sub(rf"\\\n|#[^\n]*|({words})", r"\1", command, flags=re.DOTALL)
    return any(_matches_scope(scope, pattern, quoted, _depth=_depth) for scope in _command_scopes(command))


def _strip_executable_dir(command: str, quoted: str) -> str:
    """Normalize a direct executable path without promoting file arguments to commands."""
    if "/" not in command:
        return command
    first = re.match(rf"""\s*((?:{quoted}|[^\s'"\\<>])+)(?=\s|$)""", command, flags=re.DOTALL)
    if first is None or "/" not in first[1] or re.match(r"[A-Za-z_]\w*(?:\[[^]]+\])?\+?=", first[1]):
        return command
    name = shlex.split(first[1])[0].rsplit("/", 1)[-1]
    # A quoted path can contain spaces. Never turn one word into a script.
    return name + command[first.end():] if re.fullmatch(r"[\w.-]+", name) else command


_PYTEST_COMMAND = r"(^|[\s;&|])(?:python\s+-m\s+)?(?:pytest|py\.test)(\s|$)"
_SEARCH_COMMAND = r"(^|[\s;&|])(?:rg|grep)(\s|$)"
# Consume Git global option operands so a directory named "diff" is not a subcommand.
_GIT_OPTION = r"(?:-[Cc]\s*\S+|--(?:git-dir|work-tree|config-env)=\S+|--no-pager|--paginate|-[pP])"
_GIT_DIFF_COMMAND = rf"(^|[\s;&|])git\s+(?:{_GIT_OPTION}\s+)*diff(\s|$)"


def _matches_scope(command: str, pattern: str, quoted: str, *, _depth: int = 0) -> bool:
    # Keep quoted arguments intact until we know whether one is a shell
    # script. For other commands do not turn "git diff" into two words.
    parents: list[str] = []
    current = ""

    def matches(current: str) -> bool:
        current, script = _unwrap_command(current)
        current = _strip_executable_dir(current, quoted)
        if re.match(r"\s*(?:echo|printf)(?:\s|$)", current):
            return False
        if re.match(r"\s*(?:[^\s]*/)?(?:which|type)(?:\s|$)", current):
            return False
        if re.match(r"\s*command\s+(?:-\S+\s+)*-[a-zA-Z]*[vV][a-zA-Z]*(?:\s|$)", current):
            return False
        if script is not None:
            # Only the first operand after -c is a script. The rest is data.
            if _depth >= _MAX_SHELL_UNWRAP_DEPTH or not script:
                return False
            if "<<" in script:
                script = _strip_literal_cat_heredocs(script)
            return _matches_command(script, pattern, _depth=_depth + 1)
        shell = re.match(
            r"\s*(?:[^\s]*/)?(?:sh|bash|dash|zsh|ksh)\s+(?:-\w+\s+)*?-[a-zA-Z]*c[a-zA-Z]*\s+",
            current,
        )
        if shell:
            try:
                shlex.split(current[shell.end():])
            except ValueError:
                return bool(re.search(pattern, current))
        masked = re.sub(quoted, "_", current, flags=re.DOTALL)
        if "'" in masked or '"' in masked:
            return bool(re.search(pattern, current))
        # A direct tool owns its operands. In "rg pytest" only rg runs.
        # Pipelines and command substitutions have separate scopes.
        direct = masked.lstrip()
        for tool in (_PYTEST_COMMAND, _SEARCH_COMMAND, _GIT_DIFF_COMMAND):
            if re.match(tool, direct):
                return tool == pattern
        return bool(re.search(pattern, masked))

    # A redirect ends the preceding word. Keep its operand attached to the
    # operator so a filename like "pytest" cannot count as another command.
    # Leave <(...) and >(...) to the existing process substitution handling.
    redirect = r"(?:&>>?|>&|>\||>>|<&|<>|<<<|<<|[<>](?!\())[ \t]*"
    for part in re.split(rf"({quoted}|{redirect}|[;&|\n()])", command, flags=re.DOTALL):
        # An escaped newline outside quotes joins the next line without adding a space.
        if not part or part == "\\\n":
            continue
        if part.startswith(("<", ">", "&>")):
            current += " " + part.rstrip(" \t")
            continue
        if part not in (";", "&", "|", "\n", "(", ")"):
            current += part
            continue
        if matches(current):
            return True
        if part == "(":
            parents.append(current)
        current = parents.pop() if part == ")" and parents else ""
    return matches(current)


def _is_pytest_command(command: str) -> bool:
    return _matches_command(command, _PYTEST_COMMAND)


def _is_git_diff_command(command: str) -> bool:
    return _matches_command(command, _GIT_DIFF_COMMAND)


def _is_search_command(command: str) -> bool:
    return _matches_command(command, _SEARCH_COMMAND)


def reconstruct_openclaw_jsonl_session(
    path: Path,
    *,
    session_ids: set[str] | None = None,
    instance_ids: set[str] | None = None,
    window: tuple[int, int] | None = None,
    include_steps: bool = True,
) -> dict[str, Any] | None:
    """Reconstruct one transcript, optionally omitting per-step payloads.

    ``include_steps=False`` performs the same validation and selection but
    keeps only lightweight session metadata, so a recorder can preflight many
    transcripts without retaining every reconstructed step in memory.
    """
    session_id: str | None = None
    header_ns: int | None = None
    selected_header = False
    conflicting_header = False
    mixed_sessions = False
    first_user_msg: str | None = None
    steps: list[dict[str, Any]] = []
    models: dict[str, None] = {}
    providers: set[str] = set()
    first_ts: int | None = None
    last_ts: int | None = None
    first_step_ts: int | None = None
    step_count = 0
    total_input = 0
    total_output = 0
    total_cache_read = 0
    total_cache_write = 0
    total_reasoning = 0
    total_reported = 0
    max_step_input = 0
    max_step_output = 0
    total_cost = 0.0
    has_cost = False
    tool_call_count = 0
    tool_result_count = 0
    failed_tool_result_count = 0
    exec_command_count = 0
    pytest_command_count = 0
    git_diff_command_count = 0
    search_command_count = 0
    file_read_tool_count = 0
    file_edit_tool_count = 0
    tool_call_counts: Counter[str] = Counter()
    tool_result_counts: Counter[str] = Counter()
    pending_tool_responses: list[dict[str, Any]] = []
    pending_response_metrics: Counter[str] = Counter()

    summary_version = _session_version(path) if not include_steps else None
    with closing(_iter_jsonl(path)) as entries:
        for entry in entries:
            timestamp_ns = _timestamp_ns(entry)
            if entry.get("type") == "session":
                raw_id = entry.get("id")
                if isinstance(raw_id, str) and raw_id:
                    session_id = session_id or raw_id
                    if raw_id == session_id and header_ns is None:
                        header_ns = timestamp_ns
                    if session_ids is not None and raw_id in session_ids:
                        selected_header = True
                    if raw_id != session_id:
                        conflicting_header = True
            if timestamp_ns is not None:
                first_ts = timestamp_ns if first_ts is None else min(first_ts, timestamp_ns)
                last_ts = timestamp_ns if last_ts is None else max(last_ts, timestamp_ns)

            # Metadata may select the active branch or quote a whole message.
            # Only message entries and legacy untyped rows carry turns.
            if entry.get("type", "message") != "message":
                continue

            role = _entry_role(entry)
            # Legacy transcripts can end with extra headers. Only a subsequent
            # message risks associating a prompt, tool result or usage with the wrong run.
            if conflicting_header and (role is not None or _entry_usage(entry)):
                mixed_sessions = True
            if role == "user":
                if first_user_msg is None:
                    first_user_msg = _prompt_text(entry)
                continue
            # Keep only the first representation of tool and assistant turns.
            parts = next(_entry_parts(entry), [])
            if role == "toolResult":
                tool_response = _tool_response_from_entry(entry, parts)
                if include_steps:
                    pending_tool_responses.append(tool_response)
                tool_result_count += 1
                response_tool_name = _tool_name(tool_response.get("tool_name"))
                tool_result_counts[response_tool_name] += 1
                failed = int(_is_failed_tool_response(tool_response))
                failed_tool_result_count += failed
                if include_steps:
                    pending_response_metrics["tool_response_count"] += 1
                    pending_response_metrics["failed_tool_response_count"] += failed

            # Older usage records may omit the role. Tool results must stay
            # pending until the next model turn, even if they carry usage.
            if role is not None and role != "assistant":
                continue

            # Tool activity belongs to the session even when the provider
            # omits usage. Only measured turns contribute steps and tokens.
            tool_calls = _tool_call_parts(parts) if role == "assistant" else []
            for tool_call in tool_calls:
                call_name = _tool_name(tool_call.get("name"))
                tool_call_counts[call_name] += 1
                tool_call_count += 1
                if call_name == "read":
                    file_read_tool_count += 1
                if call_name in {"edit", "write"}:
                    file_edit_tool_count += 1
                command = _exec_command_from_tool_call(tool_call)
                if command is None:
                    continue
                exec_command_count += 1
                command = _strip_literal_cat_heredocs(command)
                if _is_pytest_command(command):
                    pytest_command_count += 1
                if _is_git_diff_command(command):
                    git_diff_command_count += 1
                if _is_search_command(command):
                    search_command_count += 1

            raw_usage = _entry_usage(entry)
            usage = _normalize_usage(raw_usage)
            if not usage:
                continue

            input_tokens = int(usage.get("input_tokens", 0))
            output_tokens = int(usage.get("output_tokens", 0))
            cache_read_tokens = int(usage.get("cache_read_tokens", 0))
            cache_write_tokens = int(usage.get("cache_write_tokens", 0))
            reasoning_tokens = int(usage.get("reasoning_tokens", 0))
            reported_tokens = int(usage.get("total_tokens", 0))
            cost = usage.get("cost")
            if isinstance(cost, int | float):
                total_cost += float(cost)
                has_cost = True

            model = _entry_model(entry, raw_usage)
            provider = _entry_provider(entry, raw_usage)
            if model:
                models[model] = None
            if provider:
                providers.add(provider)

            if include_steps:
                step: dict[str, Any] = {
                    "step_index": step_count,
                    "event_id": entry.get("id") or f"{path.stem}:{step_count}",
                    "trace_id": session_id,
                    "timestamp_ns": timestamp_ns,
                    "model": model,
                    "provider": provider,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "reasoning_tokens": reasoning_tokens,
                    "total_tokens": reported_tokens,
                }
                if timestamp_ns is not None:
                    step["timestamp"] = ns_to_iso(timestamp_ns)
                if cache_read_tokens:
                    step["cache_read_tokens"] = cache_read_tokens
                if cache_write_tokens:
                    step["cache_write_tokens"] = cache_write_tokens
                if isinstance(cost, int | float):
                    step["cost"] = float(cost)
                step["tool_call_count"] = len(tool_calls)
                _attach_tool_responses(step, pending_tool_responses, pending_response_metrics)
                pending_tool_responses = []
                pending_response_metrics.clear()
                if role == "assistant" and parts:
                    step["assistant_output"] = [_format_assistant_part(part) for part in parts]
                steps.append(step)
            if timestamp_ns is not None and first_step_ts is None:
                first_step_ts = timestamp_ns
            step_count += 1
            total_input += input_tokens
            total_output += output_tokens
            total_cache_read += cache_read_tokens
            total_cache_write += cache_write_tokens
            total_reasoning += reasoning_tokens
            total_reported += reported_tokens
            max_step_input = max(max_step_input, input_tokens)
            max_step_output = max(max_step_output, output_tokens)

    if not step_count:
        return None
    if include_steps and pending_tool_responses:
        _attach_tool_responses(steps[-1], pending_tool_responses, pending_response_metrics)

    issue_id = extract_issue_id(first_user_msg) or _local_agent_id_from_session_file(path)
    session_id = session_id or path.stem
    if session_ids is not None:
        # A requested session can be hidden behind the first ID in a joined file.
        if session_id not in session_ids and not (mixed_sessions and selected_header):
            return None
    elif window is not None:
        if not issue_id:
            logger.warning("Skipping OpenClaw session without issue_id: %s", session_id)
            return None
        if instance_ids is not None and issue_id not in instance_ids:
            return None
        if first_step_ts is not None:
            if not (window[0] <= first_step_ts <= window[1]):
                return None
        elif header_ns is not None and not (window[0] <= header_ns <= window[1]):
            return None
    if mixed_sessions:
        raise ExtractionError(f"Found multiple OpenClaw sessions in {path}. Split the file and retry.")
    # A session header can arrive late. Only selected traces should need
    # the tokenizer, which may have to fetch the vocabulary on first use.
    tool_result_chars = 0
    tool_result_lines = 0
    tool_result_tokens_approx = 0
    for step in steps:
        step["trace_id"] = session_id
        metrics = _tool_response_text_metrics(step.get("tool_responses", []))
        step.update(metrics)
        tool_result_chars += metrics["tool_response_chars"]
        tool_result_lines += metrics["tool_response_lines"]
        tool_result_tokens_approx += metrics["tool_response_tokens_approx"]

    # Summaries must not retain the responses of a whole transcript.
    # Stream them again only when the session was selected and has results.
    if summary_version is not None and tool_result_count:
        if _session_version(path) != summary_version:
            raise ExtractionError(f"OpenClaw session changed during analysis: {path}")
        with closing(_summary_responses(path)) as responses:
            metrics = _tool_response_text_metrics(responses)
        if _session_version(path) != summary_version:
            raise ExtractionError(f"OpenClaw session changed during analysis: {path}")
        tool_result_chars = metrics["tool_response_chars"]
        tool_result_lines = metrics["tool_response_lines"]
        tool_result_tokens_approx = metrics["tool_response_tokens_approx"]

    result = {
        "source": "openclaw-jsonl",
        "session_id": session_id,
        "trace_ids_included": [session_id],
        "session_file": str(path),
        "initial_user_message": first_user_msg,
        "issue_id": issue_id,
        "total_steps": step_count,
        "llm_turn_count": step_count,
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_cache_read_tokens": total_cache_read,
        "total_cache_write_tokens": total_cache_write,
        "total_reasoning_tokens": total_reasoning,
        "total_reported_tokens": total_reported,
        "max_step_input_tokens": max_step_input,
        "max_step_output_tokens": max_step_output,
        "tool_call_count": tool_call_count,
        "tool_result_count": tool_result_count,
        "failed_tool_result_count": failed_tool_result_count,
        "tool_call_counts": dict(sorted(tool_call_counts.items())),
        "tool_result_counts": dict(sorted(tool_result_counts.items())),
        "tool_result_chars": tool_result_chars,
        "tool_result_lines": tool_result_lines,
        "tool_result_tokens_approx": tool_result_tokens_approx,
        "exec_command_count": exec_command_count,
        "pytest_command_count": pytest_command_count,
        "git_diff_command_count": git_diff_command_count,
        "search_command_count": search_command_count,
        "file_read_tool_count": file_read_tool_count,
        "file_edit_tool_count": file_edit_tool_count,
        # Finite step costs can still overflow when accumulated.
        "total_cost": total_cost if has_cost and math.isfinite(total_cost) else None,
        "models": list(models),
        "providers": sorted(providers),
        "first_event_at": ns_to_iso(first_ts) if first_ts is not None else None,
        "last_event_at": ns_to_iso(last_ts) if last_ts is not None else None,
    }
    if include_steps:
        result["steps"] = steps
    return result


def _profile_path_stat(path: Path) -> os.stat_result | None:
    """Treat absent optional paths as missing, not inaccessible ones."""
    try:
        return path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise ExtractionError(f"Cannot inspect OpenClaw path {path}: {exc}") from exc


def _profile_path_mode(path: Path) -> int:
    info = _profile_path_stat(path)
    return info.st_mode if info is not None else 0


def _profile_entries(directory: Path, *, optional: bool = True) -> list[Path]:
    # Path.glob suppresses scan errors. Once a directory is present, even
    # an error midway through enumeration must abort the whole collection.
    if optional and not stat.S_ISDIR(_profile_path_mode(directory)):
        return []
    try:
        return sorted(directory.iterdir())
    except OSError as exc:
        raise ExtractionError(f"Cannot scan OpenClaw directory {directory}: {exc}") from exc


def _session_files_in_profile(profile_dir: Path) -> list[Path]:
    agents = _profile_entries(profile_dir / "agents")
    # OpenClaw writes <id>.trajectory.jsonl beside the transcript. Counting
    # that sidecar as a session also masks the SQLite-only diagnostic.
    sessions = [
        path
        for agent in agents
        for path in _profile_entries(agent / "sessions")
        if path.match("*.jsonl") and not path.match("*.trajectory.jsonl")
    ]
    if not sessions:
        _reject_sqlite_only_profile(profile_dir, agents)
    return sessions


def _reject_sqlite_only_profile(profile_dir: Path, agents: list[Path]) -> None:
    """Don't mistake SQLite-only transcripts for an empty run."""
    candidates = (agent / "agent/openclaw-agent.sqlite" for agent in agents)
    stores = [store for store in candidates if _profile_path_mode(store)]
    if not stores:
        return
    raise ExtractionError(
        f"OpenClaw profile {profile_dir} has no session JSONL but does have "
        f"{len(stores)} agent SQLite store(s) (first: {stores[0]}); this OpenClaw "
        "build records transcripts in SQLite, so JSONL trace extraction would "
        "report an empty run instead of failing. Use the SQLite reader instead."
    )


def resolve_trace_path(value: str | Path, *, label: str) -> Path:
    """Validate and resolve a trace path without misexpanding ``./~/...`` or blank HOME."""
    raw = os.fspath(value)
    if not raw.strip():
        raise ExtractionError(f"Invalid {label}: path must be non-empty")
    if any(unicodedata.category(ch) == "Cc" for ch in raw):
        raise ExtractionError(f"Invalid {label}: path must not contain control characters")
    if not raw.startswith("~"):
        path = Path(raw)
        if str(path).startswith("~"):
            return Path.cwd() / path
        return path
    try:
        return expand_home_path(raw)
    except ValueError as exc:
        raise ExtractionError(f"Invalid {label}: {exc}") from exc


def _iter_session_files(
    profiles_root: Path | None,
    profile_dirs: Iterable[str | Path] | None,
) -> list[Path]:
    if profile_dirs is None:
        if profiles_root is None:
            return []
        profiles_root = resolve_trace_path(profiles_root, label="profiles_root")
        if not _profile_path_mode(profiles_root):
            logger.warning("OpenClaw profiles dir not found, skipping JSONL trace record: %s", profiles_root)
            return []
        candidates: Iterable[Path] = _profile_entries(profiles_root, optional=False)
    else:
        candidates = [resolve_trace_path(path, label="profile_dirs") for path in profile_dirs]

    session_files: list[Path] = []
    seen_profiles: set[tuple[int, int] | Path] = set()
    for profile_dir in candidates:
        info = _profile_path_stat(profile_dir)
        if info is None:
            logger.warning("OpenClaw profile dir not found, skipping JSONL trace record: %s", profile_dir)
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        # Resolved paths can still differ in case or Unicode spelling.
        # Keep the first selected path for reporting.
        try:
            identity = (info.st_dev, info.st_ino) if info.st_ino else profile_dir.resolve()
        except OSError as exc:
            raise ExtractionError(f"Cannot resolve OpenClaw profile {profile_dir}: {exc}") from exc
        if identity in seen_profiles:
            continue
        seen_profiles.add(identity)
        session_files.extend(_session_files_in_profile(profile_dir))
    return sorted(session_files)


def _trace_started_in_window(
    steps: list[dict[str, Any]], start_ns: int, end_ns: int, *, header_ns: int | None = None
) -> bool:
    for step in steps:
        if not isinstance(step, dict):
            continue
        timestamp_ns = step.get("timestamp_ns")
        if isinstance(timestamp_ns, int):
            return start_ns <= timestamp_ns <= end_ns
    # A header can date the session without assigning a time to any step.
    return header_ns is None or start_ns <= header_ns <= end_ns


def iter_openclaw_jsonl_traces(
    *,
    profiles_root: str | Path | None = DEFAULT_OPENCLAW_PROFILES_DIR,
    profile_dirs: Iterable[str | Path] | None = None,
    start_ns: int,
    end_ns: int,
    instance_ids: set[str] | None = None,
    session_ids: set[str] | None = None,
    summary_only: bool = False,
    _recording_refs: bool = False,
) -> list[dict[str, Any]]:
    """Return OpenClaw JSONL traces matching explicit sessions or a time window.

    ``summary_only=True`` omits steps but keeps the initial prompt and metrics.
    The recorder needs only the session identity, path and sort key until it
    rereads each selected transcript.
    """
    summary_only = summary_only or _recording_refs
    traces: list[dict[str, Any]] = []
    root = resolve_trace_path(profiles_root, label="profiles_root") if profiles_root is not None else None
    # Aliases can supply different fallback session or agent IDs. Only a
    # matching path may claim the file, preferring direct paths on ties.
    seen: set[tuple[Path, int, int] | Path] = set()
    files = _iter_session_files(root, profile_dirs)
    for session_file in sorted(files, key=Path.is_symlink):
        try:
            info = session_file.stat()
        except OSError as exc:
            raise ExtractionError(f"Cannot inspect OpenClaw session {session_file}: {exc}") from exc
        # Scope file identity to <profile>/agents/<agent>/sessions/*.jsonl.
        key = (session_file.parents[3], info.st_dev, info.st_ino) if info.st_ino else session_file
        if key in seen:
            continue
        trace_data = reconstruct_openclaw_jsonl_session(
            session_file,
            session_ids=session_ids,
            instance_ids=instance_ids,
            window=(start_ns, end_ns),
            include_steps=not summary_only,
        )
        if trace_data is None:
            continue
        if _recording_refs:
            trace_data = {name: trace_data[name] for name in ("session_id", "session_file", "first_event_at")}
        if summary_only:
            trace_data["_recording_summary"] = True
        seen.add(key)
        traces.append(trace_data)
    traces.sort(key=lambda item: item.get("first_event_at") or "")
    return traces
