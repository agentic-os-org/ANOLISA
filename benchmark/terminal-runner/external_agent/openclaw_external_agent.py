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

"""
OpenClawExternalAgent - Host-side OpenClaw agent adapter for Harbor.

Architecture:
  OpenClaw (host LLM) <-> OpenClawExternalAgent (router) <-> Harbor Docker container

  1. Harbor calls ``setup()`` to detect the Docker container and validate OpenClaw.
  2. Harbor calls ``run()`` which enters an agent loop:
     a. OpenClaw (host subprocess) generates bash commands via LLM inference.
     b. Router extracts commands from OpenClaw's JSON/text output.
     c. Router executes commands via ``environment.exec()`` inside the container.
     d. Results are fed back to OpenClaw for the next iteration.
  3. On completion, ``AgentContext`` is populated with execution metadata.

This is *not* an installed agent (``BaseInstalledAgent``).  It extends
``BaseAgent`` directly and is loaded at runtime via Harbor's
``--agent-import-path`` mechanism:

    harbor run --agent-import-path external_agent.openclaw_external_agent:OpenClawExternalAgent \
               -p dataset/my-task -m openai/my-model ...

Environment variables
--------------------
.. list-table::
   :header-rows: 1

   * - Variable
     - Default
     - Description
   * - ``OPENCLAW_VERSION``
     - ``"2026.4.14"``
     - Version string reported by ``version()``.
   * - ``OPENCLAW_AGENT_ID``
     - ``"main"``
     - OpenClaw agent-id used in the ``--agent`` flag.
   * - ``OPENCLAW_TIMEOUT``
     - ``"600"``
     - Per-call timeout (seconds) passed as ``--timeout`` to OpenClaw.
       Also used as the floor for the subprocess total-timeout guard
       (the guard is ``max(OPENCLAW_TIMEOUT, 600)``).
   * - ``OPENCLAW_NO_OUTPUT_TIMEOUT``
     - ``"500"``
     - Kill the OpenClaw subprocess after this many seconds with zero
       stdout (API-hang detection).
   * - ``OPENCLAW_THINKING``
     - ``"off"``
     - OpenClaw thinking mode (``"off"`` / ``"low"`` / ``"high"``).
   * - ``OPENCLAW_MAX_ITERATIONS``
     - ``"0"``
     - Max agent-loop iterations (0 = unlimited).
   * - ``OPENCLAW_MAX_STDOUT_BYTES``
     - ``"102400"``
     - Kill OpenClaw subprocess if stdout exceeds this (infinite-generation guard).
   * - ``DOCKER_EXEC_TIMEOUT``
     - ``"600"``
     - Per-command ``environment.exec()`` timeout in seconds.
   * - ``DOCKER_INSPECT_TIMEOUT``
     - ``"30"``
     - Per-call timeout (seconds) for host ``docker ps`` and
       ``docker inspect`` subprocesses during ``setup()``.
   * - ``DATASET_DIR``
     - ``"dataset"``
     - Path to the task dataset directory (used to locate ``skill.md`` /
       ``solution/solve.sh``).  Relative to the working directory from
       which ``harbor run`` is invoked (the repo root by default).
   * - ``SKILL_FROM_SOLUTION``
     - ``"0"``
     - Set to ``"1"`` to enable auto-generated skill hints from
       ``solution/solve.sh`` (disabled by default for fair benchmark
       evaluation).
"""

from __future__ import annotations

import asyncio
import copy
import glob
import json
import logging
import math
import os
import re
import selectors
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

__all__ = ["OpenClawExternalAgent"]

_log = logging.getLogger(__name__)
_LOG_PREFIX = "OpenClaw"
_STDLIB_POPEN = subprocess.Popen
_STDLIB_CREATE_SUBPROCESS_EXEC = asyncio.create_subprocess_exec
_JSON_CONTAINER_RE = re.compile(r"[\[{]")

_NEGATION = (
    r"\b(?:not|never|cannot|avoid|without|before|until|instead\s+of|no\s+longer|"
    r"(?:do|does|did|ca|wo|should|would|could|must|is|are|has|have)n['\u2019]t)\b"
)
_NEGATED_TASK_COMPLETE_RE = re.compile(
    _NEGATION + r"[^.\n!?;]*\bTASK_COMPLETE\b", re.IGNORECASE
)
_COMPLETION_REFUSAL_RE = re.compile(
    rf"{_NEGATION}\s+(?:(?:to|yet)\s+)?"
    r"(?:claim|confirm|declare|emit|output|report|say|signal)\s+"
    r"\*{0,3}TASK_COMPLETE\b",
    re.IGNORECASE,
)
_TASK_COMPLETE_TOKEN_RE = re.compile(r"\bTASK_COMPLETE\b", re.IGNORECASE)
_JSON_STATUS_KEY_RE = re.compile(r'"(TASK_COMPLETE)"(?=[ \t\r\n]*:)', re.IGNORECASE)
_FALSE_TASK_COMPLETE_RE = re.compile(
    r"""\bTASK_COMPLETE\b["']?\*{0,3}[ \t\r\n]*"""
    r"(?:is(?:[ \t]+not|n't)[ \t]+(?:yet[ \t]+)?true\b|"
    r"""(?:[:=]|is(?:[ \t]+still)?\b)\*{0,3}[ \t\r\n]*\*{0,3}["']?"""
    r"(?P<emphasis>_{0,3})"
    # A period before whitespace or the end of the reply can end a sentence.
    r"(?:false|null|no|pending|incomplete|in[ \t]+progress|"
    r"-?0(?:\.0+)?(?:e[+-]?[0-9]+)?(?!\.\S))"
    # Underscores are word characters. Check the boundary after the closing
    # emphasis to distinguish _false_ from identifiers like _false_positive_.
    r"(?P=emphasis)(?!\w))",
    re.IGNORECASE,
)
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
# Keep the visible label of an inline link. A destination can contain a
# parenthesized filename or be enclosed in angle brackets when it has spaces.
_INLINE_LINK_RE = re.compile(
    r"(?<!\\)\[(?P<label>(?:\\.|[^\[\]\\\n])*)\]\([ \t]*"
    r"(?:<[^<>\n]*>|(?:\\.|[^\s()<>\\]|\([^\s()]*\))+)"
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)"""
)
# A standalone Markdown reference definition has no visible status text.
_LINK_DEFINITION_RE = re.compile(
    r"^[ ]{0,3}\[[^\[\]\n]+\]:[ \t]*(?:<[^<>\n]*>|[^\s<>]+)"
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*$""",
    re.MULTILINE,
)
_STRIKETHROUGH_RE = re.compile(
    # Inline-code blanking can introduce whitespace just inside the markers;
    # accept it so a withdrawn marker remains recognized as strikethrough.
    r"(?<![\\~])~~(?!~)(?:(?!~~).)+?(?<![\\~])~~(?!~)", re.DOTALL
)
_PROSE_MARKUP_RE = re.compile(
    _INLINE_CODE_RE.pattern + r"|<!--.*?(?P<end>-->|$)", re.DOTALL
)
_PARAGRAPH_BREAK_RE = re.compile(r"^[ \t]*(?:>.*)?$", re.MULTILINE)
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)$")
_SHELL_FENCE_LANGS = frozenset({"bash", "sh", "shell"})
_HEREDOC_OP_RE = re.compile(
    r"(?<!<)<<(?!<)(-?)\s*"
    r"""(?:'([^'\r\n]+)'|"([^"\\\r\n]+)"|\\?([A-Za-z0-9_.:@-]+))"""
    r"(?=$|[\s;|&<>()])"
)


class _MarkdownSegment(NamedTuple):
    """One prose or fenced-code segment extracted from an agent reply."""

    is_fenced: bool
    closed: bool
    language: str
    content: str


def _opening_fence(line: str) -> re.Match[str] | None:
    match = _FENCE_OPEN_RE.match(line)
    if match and match[1].startswith("`") and "`" in match[2]:
        return None
    return match


def _visible_prose(prose: str, in_comment: bool) -> tuple[str, bool]:
    """Keep text around HTML comments and carry open comments across fences."""
    if in_comment:
        _, end, prose = prose.partition("-->")
        if not end:
            return "", True
    if "<!--" not in prose:
        return prose, False

    parts = []
    start = 0
    for token in _PROSE_MARKUP_RE.finditer(prose):
        if token[1]:  # Inline code can contain a literal comment delimiter.
            continue
        parts.append(prose[start : token.start()])
        if not token["end"]:
            return "".join(parts), True
        parts.append(" " + "\n" * token[0].count("\n"))
        start = token.end()
    parts.append(prose[start:])
    return "".join(parts), False


def _split_markdown_segments(text: str) -> list[_MarkdownSegment]:
    """Split *text* into top-level prose and fenced code block segments.

    Follows CommonMark fenced-block rules (matching fence character, closing
    fence length >= opening length, no backticks in a backtick fence's info
    string, and unclosed fences extending to EOF) while also accepting a
    closing fence placed directly at the end of a code line (e.g.
    ``ls /app``` ``) so single-line compact replies stay compatible.
    """
    if not text:
        return []

    segments: list[_MarkdownSegment] = []
    prose_lines: list[str] = []
    in_comment = False
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_indent = 0
    fence_lang = ""
    fence_lines: list[str] = []

    lines = re.split(r"\r?\n", text)
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not in_fence:
            # A comment can enclose an entire example fence. Once a real
            # fence starts, its contents (including heredocs) stay literal.
            match = None if in_comment else _opening_fence(line)
            if match:
                marker, raw_info = match.group(1), match.group(2)
                if prose_lines:
                    segments.append(
                        _MarkdownSegment(
                            is_fenced=False,
                            closed=True,
                            language="",
                            content="\n".join(prose_lines),
                        )
                    )
                    prose_lines = []
                info_tokens = raw_info.strip().split()
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                # CommonMark permits up to three spaces before a fence.
                # Keep the legacy handling of deeper or tabbed prefixes.
                prefix = line[: match.start(1)]
                fence_indent = len(prefix) if prefix in (" ", "  ", "   ") else 0
                fence_lang = info_tokens[0].lower() if info_tokens else ""
                fence_lines = []
                continue
            # Inline code can wrap within a paragraph, but never across a
            # fence. A comment can span either boundary.
            start = index - 1
            if not _PARAGRAPH_BREAK_RE.match(line):
                while index < len(lines):
                    row = lines[index]
                    if _opening_fence(row) or _PARAGRAPH_BREAK_RE.match(row):
                        break
                    index += 1
            prose, in_comment = _visible_prose(
                "\n".join(lines[start:index]), in_comment
            )
            prose_lines.append(prose)
            continue

        stripped = line.strip(" \t")
        if len(stripped) >= fence_len and set(stripped) == {fence_char}:
            segments.append(
                _MarkdownSegment(
                    is_fenced=True,
                    closed=True,
                    language=fence_lang,
                    content="\n".join(fence_lines),
                )
            )
            in_fence = False
            fence_lines = []
            continue

        if fence_indent:
            # Markdown padding would turn a heredoc terminator into data.
            leading = line[:fence_indent]
            line = leading.lstrip(" ") + line[fence_indent:]

        if fence_char == "`" and not fence_lines:
            rstripped = line.rstrip(" \t")
            body_part = rstripped.rstrip(fence_char)
            trailing_len = len(rstripped) - len(body_part)
            trailing_backslashes = len(body_part) - len(body_part.rstrip("\\"))
            if (
                trailing_len >= fence_len
                and body_part.strip()
                and trailing_backslashes % 2 == 0
            ):
                fence_lines.append(body_part)
                segments.append(
                    _MarkdownSegment(
                        is_fenced=True,
                        closed=True,
                        language=fence_lang,
                        content="\n".join(fence_lines),
                    )
                )
                in_fence = False
                fence_lines = []
                continue

        fence_lines.append(line)

    if in_fence:
        segments.append(
            _MarkdownSegment(
                is_fenced=True,
                closed=False,
                language=fence_lang,
                content="\n".join(fence_lines),
            )
        )
    elif prose_lines:
        segments.append(
            _MarkdownSegment(
                is_fenced=False,
                closed=True,
                language="",
                content="\n".join(prose_lines),
            )
        )

    return segments


def _parse_env_int(
    name: str, default: int, *, minimum: int = 1, extra_env: dict[str, str] | None = None,
) -> int:
    """Parse an integer environment override safely with lower-bound validation."""
    if extra_env and name in extra_env:
        # Invalid trial settings must not silently remove a host limit.
        default = _parse_env_int(name, default, minimum=minimum)
        raw = extra_env[name]
    else:
        raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        _log.warning(
            "%s: invalid integer for %s=%r; using default %d",
            _LOG_PREFIX, name, raw, default,
        )
        return default
    if value < minimum:
        _log.warning(
            "%s: %s=%d is below minimum %d; using default %d",
            _LOG_PREFIX, name, value, minimum, default,
        )
        return default
    return value


def _finite_config_number(raw: str) -> float:
    # Both explicit nonfinite constants and overflowing exponents can
    # otherwise turn into invalid JSON when the trial profile is written.
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("nonfinite OpenClaw configuration number")
    return value


def _load_json_dict(path: str) -> dict[str, Any]:
    """Load a UTF-8 (optional BOM) JSON mapping as an isolated deep copy."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(
                handle, parse_float=_finite_config_number, parse_constant=_finite_config_number
            )
            # A valid JSON tree can exceed the recursion limit during copying.
            if isinstance(data, dict):
                return copy.deepcopy(data)
    except (OSError, ValueError, RecursionError) as exc:
        _log.warning("%s: failed to load JSON config %s: %s", _LOG_PREFIX, path, exc)
        return {}
    _log.warning("%s: ignoring non-object JSON config %s", _LOG_PREFIX, path)
    return {}


def _write_private_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write UTF-8 JSON with owner-only (0o600) permissions."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _kill_process_tree(
    proc: subprocess.Popen[bytes], *, pgid: int | None = None
) -> None:
    """Terminate *proc* and, when it leads its own POSIX process group, its descendants."""
    if os.name == "posix":
        try:
            caller_pgid = os.getpgrp()
            target_pgid = pgid
            if target_pgid is None:
                candidate_pgid = os.getpgid(proc.pid)
                if candidate_pgid == proc.pid:
                    target_pgid = candidate_pgid
            if (
                target_pgid is not None
                and target_pgid > 0
                and target_pgid != caller_pgid
            ):
                os.killpg(target_pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _inline_status_value(match: re.Match[str]) -> str:
    """Only retain a negative flag value, never a marker from a code example."""
    value = match[0].strip("`").strip()
    return value if _FALSE_TASK_COMPLETE_RE.fullmatch("TASK_COMPLETE: " + value) else " "


def _mask_negative_json_key(match: re.Match[str]) -> str:
    """Hide only the key so blank lines still delimit Markdown paragraphs."""
    if _FALSE_TASK_COMPLETE_RE.match(match.string, match.start(1)):
        return '""'
    return match[0]


def _has_affirmative_task_complete(text: str) -> bool:
    """Return True only when *text* contains an affirmative, non-code TASK_COMPLETE signal."""
    if not text:
        return False
    for segment in _split_markdown_segments(text):
        if segment.is_fenced:
            continue
        # JSON whitespace around a colon may span multiple blank lines.
        content = _JSON_STATUS_KEY_RE.sub(_mask_negative_json_key, segment.content)
        # Code spans may wrap within prose. Blank lines and quoted examples
        # end the paragraph so unmatched backticks cannot hide a later signal.
        content = _LINK_DEFINITION_RE.sub("", content)
        for paragraph in _PARAGRAPH_BREAK_RE.split(content):
            # JSON permits a newline before or after the field separator.
            prose = _INLINE_CODE_RE.sub(_inline_status_value, paragraph)
            prose = _INLINE_LINK_RE.sub(r" \g<label> ", prose)
            prose = _STRIKETHROUGH_RE.sub(" ", prose)
            prose = _FALSE_TASK_COMPLETE_RE.sub(" ", prose)
            # Rejoin wrapped phrases like "cannot\nreport\nTASK_COMPLETE".
            # Joining every line could negate an independent final marker.
            prose = _COMPLETION_REFUSAL_RE.sub(
                lambda match: match[0].replace("\n", " "), prose
            )
            for line in prose.splitlines():
                if not _TASK_COMPLETE_TOKEN_RE.search(line):
                    continue
                # A negated mention rules out completion up to that point.
                # A later clause on the same line can still confirm it.
                start = 0
                for negation in _NEGATED_TASK_COMPLETE_RE.finditer(line):
                    start = negation.end()
                if _TASK_COMPLETE_TOKEN_RE.search(line, start):
                    return True
    return False


def _tool_request(entry: dict[str, Any]) -> dict[str, Any]:
    """Select the name and arguments from the same tool call representation."""
    name = entry.get("name")
    if not name or (isinstance(name, str) and not name.strip()):
        return _dict_or_empty(entry.get("function"))
    return entry


def _command_from_tool_entry(entry: Any) -> str | None:
    """Extract a non-empty command string from an OpenClaw or OpenAI-style exec toolCall."""
    if not isinstance(entry, dict):
        return None
    request = _tool_request(entry)
    if request.get("name") != "exec":
        return None
    raw_args: Any = request.get("arguments")
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except (ValueError, RecursionError):
            return None
    if not isinstance(raw_args, dict):
        return None
    command = raw_args.get("command")
    if isinstance(command, str) and command.strip():
        # A backslash can make the last space part of a shell argument.
        return command
    return None


def _compose_project(name: str) -> str:
    """Match the project normalization Harbor applies before Compose."""
    project = name.lower()
    if not re.match(r"[a-z0-9]", project):
        project = "0" + project
    return re.sub(r"[^a-z0-9_-]", "-", project)


def _container_matches_session(container_name: str, session_id: str) -> bool:
    """Match *session_id* against *container_name* on token boundaries."""
    cleaned = container_name.lstrip("/")
    if not cleaned or not session_id:
        return False
    if cleaned == session_id:
        return True
    # Compose sidecars share the session prefix with the task container.
    main = re.fullmatch(r"(.+)(?:-main-|_main_)[0-9]+", cleaned)
    return bool(main and re.search(
        rf"(?:^|[/_-]){re.escape(session_id)}(?:$|[/_-])", main.group(1)
    ))


def _strip_trailing_shell_comment(line: str) -> str:
    """Remove a shell comment only when its hash starts an unquoted word."""
    quote: str | None = None
    escaped = False
    at_word_boundary = True

    for index, char in enumerate(line):
        if escaped:
            escaped = False
            at_word_boundary = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            at_word_boundary = False
        elif char in ("'", '"'):
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            at_word_boundary = False
        elif quote is None:
            if char == "#" and at_word_boundary:
                return line[:index].rstrip()
            # An unquoted control operator also ends the previous word.
            at_word_boundary = char in " \t;|&()<>"

    return line


def _iter_unquoted_heredocs(line: str) -> Iterator[re.Match[str]]:
    """Yield shell heredoc operators in the order their bodies are read."""
    if "<<" not in line:
        return

    quote: str | None = None
    escaped = False
    arithmetic: list[bool] = []
    for index, char in enumerate(line):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char in ("'", '"'):
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        elif quote is not None:
            continue
        elif char == "(":
            # Inside ((...)) and $((...)), << shifts bits. Grouping keeps
            # that context, but a nested $(...) runs a shell command.
            nested = bool(arithmetic and arithmetic[-1])
            if index and line[index - 1] == "$":
                nested = False
            arithmetic.append(line.startswith("((", index) or nested)
        elif char == ")" and arithmetic:
            arithmetic.pop()
        elif char == "<" and not (arithmetic and arithmetic[-1]):
            m = _HEREDOC_OP_RE.match(line, index)
            if m:
                yield m


def _heredoc_write_target(command: str) -> str | None:
    """Recognize simple writes without dropping a command that processes stdin."""
    # A short write hint would turn an append into an overwrite.
    redirect = re.fullmatch(r"cat\s*>\s*([^\s<>&|;]+)", command)
    if redirect:
        return redirect.group(1)

    # Keep pipelines and extra redirections, including those on tee itself.
    if re.search(r"[<>&|;]", command):
        return None

    words = command.split()
    j = 0
    while j < len(words) and (
        words[j] in ("sudo", "nohup", "nice", "command")
        or (words[j] == "env" and j + 1 < len(words))
    ):
        j += 1
        while j < len(words) and "=" in words[j] and not words[j].startswith("-"):
            j += 1
    # Only a single, unflagged tee target has plain write semantics.
    if j + 2 == len(words) and words[j] == "tee" and not words[j + 1].startswith("-"):
        return words[j + 1]
    return None


def _dict_or_empty(value: Any) -> dict[str, Any]:
    """Ignore malformed optional metadata without losing the rest of the reply."""
    return value if isinstance(value, dict) else {}


def _ensure_provider_models(
    raw_existing_models: Any, model_id: str, provider_api: Any = None
) -> list[dict[str, Any]]:
    """Keep valid model declarations and append *model_id* when absent."""
    existing_models: list[dict[str, Any]] = []
    if isinstance(raw_existing_models, list):
        for entry in raw_existing_models:
            key = _dict_or_empty(entry).get("id")
            if isinstance(key, str) and key.strip():
                existing_models.append(entry)
    existing_ids = {entry["id"] for entry in existing_models}
    if model_id not in existing_ids:
        api = provider_api.strip() if isinstance(provider_api, str) else ""
        existing_models.append({
            "id": model_id,
            "name": model_id,
            "api": api or "openai-completions",
        })
    return existing_models


def _disable_selected_agent_sandbox(
    agents_config: dict[str, Any], agent_id: str
) -> None:
    """Disable per-agent sandbox overrides on the selected ``agents.list`` entry."""
    raw_list = agents_config.get("list")
    if not isinstance(raw_list, list):
        return

    target_id = agent_id.strip().lower()
    entries = [entry for entry in raw_list if isinstance(entry, dict)]
    matched = [
        entry
        for entry in entries
        if isinstance(entry.get("id"), str)
        and entry["id"].strip().lower() == target_id
    ]
    if not matched and target_id == "main":
        matched = [entry for entry in entries if entry.get("default") is True]

    for entry in matched:
        if "sandbox" in entry:
            entry["sandbox"] = {"mode": "off"}


def _no_output_timeout(stdout: str, stderr: str) -> bool:
    """Only the guard's final diagnostic line signals a no-output retry."""
    if stdout:
        return False
    last_line = stderr.rstrip().rpartition("\n")[2]
    return re.fullmatch(
        rf"(?:{re.escape(_LOG_PREFIX)}: )?no stdout for [0-9]+s \(likely API hang\)",
        last_line,
    ) is not None


def _has_tool_name(call: Any) -> bool:
    """An ID or partial arguments alone cannot identify a tool call."""
    if not isinstance(call, dict):
        return False
    name = _tool_request(call).get("name")
    return isinstance(name, str) and bool(name.strip())


def _has_payload_content(item: Any) -> bool:
    """A blank text placeholder must not shadow a reply on the other stream."""
    if not isinstance(item, dict):
        return False
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return True
    content = item.get("content")
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        # Only visible text can drive a turn. Thinking and tool results
        # must not hide an explicit failure on the other stream.
        text = block.get("text")
        if block.get("type") == "text" and isinstance(text, str) and text.strip():
            return True
        # A named tool call can be a valid turn even without an exec command.
        if block.get("type") in ("toolCall", "function") and _has_tool_name(block):
            return True
    return False


def _has_reply_fields(reply: dict[str, Any] | None) -> bool:
    """Distinguish a reply envelope from standalone JSON log records."""
    if not reply:
        return False
    meta = _dict_or_empty(reply.get("meta"))
    payloads = reply.get("payloads")
    if isinstance(payloads, list) and (
        _turn_failed(reply) or any(_has_payload_content(item) for item in payloads)
    ):
        return True
    for key in ("finalAssistantVisibleText", "finalAssistantRawText"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return True
    for key in ("toolCalls", "tool_calls"):
        calls = meta.get(key)
        if isinstance(calls, list) and any(_has_tool_name(call) for call in calls):
            return True
    return False


class _RepeatedFields(dict[str, Any]):
    """Keep source pairs alongside normal last-value dictionary lookup."""

    pairs: list[tuple[str, Any]]


def _reply_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) == len(pairs):
        return fields
    repeated = _RepeatedFields(fields)
    repeated.pairs = pairs
    return repeated


def _status_values(obj: Any, key: str) -> list[Any]:
    if isinstance(obj, _RepeatedFields):
        return [value for name, value in obj.pairs if name == key]
    return [_dict_or_empty(obj).get(key)]


def _failed_stop_reason(reply: dict[str, Any] | None) -> str | None:
    for meta in _status_values(reply, "meta"):
        for reason in _status_values(meta, "stopReason"):
            if reason in ("error", "aborted", "length"):
                return reason
    return None


def _turn_failed(reply: dict[str, Any] | None) -> bool:
    """An explicit failure survives a later duplicate in the same envelope."""
    if _failed_stop_reason(reply):
        return True
    for meta in _status_values(reply, "meta"):
        # Diagnostic metadata often has neither field. Skip both repeated-key scans.
        if not isinstance(meta, dict) or ("aborted" not in meta and "error" not in meta):
            continue
        if any(value is True for value in _status_values(meta, "aborted")):
            return True
        for error in _status_values(meta, "error"):
            for kind in _status_values(error, "kind"):
                if isinstance(kind, str) and kind.strip():
                    return True
    return False


def _routing_reply(reply: dict[str, Any] | None) -> dict[str, Any]:
    """Route only successful payloads when a turn includes diagnostics."""
    if not reply:
        return {}
    payloads = reply.get("payloads")
    if not isinstance(payloads, list):
        return reply
    usable = [
        item
        for item in payloads
        if not any(value is True for value in _status_values(item, "isError"))
    ]
    if len(usable) == len(payloads):
        return reply
    # Aggregate metadata can mirror failed text or tool calls without
    # carrying their per-payload error flag.
    return {"payloads": usable}


def _token_count(value: object) -> int | None:
    """Accept whole JSON numbers, excluding booleans and negative counts."""
    if isinstance(value, Decimal):
        # Keep the previous magnitude bound for exponent notation before
        # converting to int. A tiny nonzero fraction must not round to zero.
        if not value.is_finite() or value.adjusted() > 308 or value != value.to_integral_value():
            return None
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _session_id(agent_meta: Any) -> str | None:
    value = _dict_or_empty(agent_meta).get("sessionId")
    # JSON escapes can decode to values that cannot be passed to the
    # next CLI invocation or used as a UTF-8 transcript name.
    if not isinstance(value, str) or re.search(r"[\x00\ud800-\udfff]", value):
        return None
    return value.strip() or None


def _reply_session_id(reply: dict[str, Any] | None) -> str | None:
    return _session_id(_dict_or_empty((reply or {}).get("meta")).get("agentMeta"))


def _session_transcript(sessions_dir: str, session_id: str | None) -> str | None:
    """Select one transcript before inspecting usage, even for empty trials."""
    expected = f"{session_id}.jsonl" if session_id else None
    newest: str | None = None
    newest_ns = 0
    tied = False
    for path in sorted(glob.glob(os.path.join(glob.escape(sessions_dir), "*.jsonl"))):
        name = os.path.basename(path)
        if expected and name != expected:
            continue
        # OpenClaw can finish writing a trajectory after the last reply.
        if name.endswith(".trajectory.jsonl"):
            continue
        try:
            info = os.stat(path)
        except OSError:
            # Files can disappear between discovery and metadata collection.
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if expected:
            return path
        if newest is None or info.st_mtime_ns > newest_ns:
            newest, newest_ns = path, info.st_mtime_ns
            tied = False
        elif info.st_mtime_ns == newest_ns:
            tied = True
    # Filename order does not identify the active session.
    return None if tied else newest


_DUPLICATE_FIELD = object()


def _session_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Mark repeated fields so usage validation rejects ambiguous measurements
    # without discarding a round for duplicates in unrelated tool metadata.
    fields: dict[str, Any] = {}
    for key, value in pairs:
        fields[key] = _DUPLICATE_FIELD if key in fields else value
    return fields


class _SessionHeader(NamedTuple):
    session_id: str | None


_UNLINKED = object()
_RoundUsage = tuple[int, int]


class _SessionRound(NamedTuple):
    usage: _RoundUsage
    previous: _SessionRound | None


class _SessionLinkError(ValueError):
    """The active transcript cannot be determined from the entry links."""


def _session_record(
    line: bytes,
) -> _SessionHeader | tuple[object, object, _RoundUsage | None] | None:
    """Decode once, retaining only the header ID or entry links and counts."""
    try:
        event = json.loads(
            line.decode("utf-8-sig"), object_pairs_hook=_session_object, parse_float=Decimal
        )
    except (ValueError, RecursionError, InvalidOperation):
        # A damaged JSONL record must not discard neighboring measurements.
        return None
    if not isinstance(event, dict):
        return None
    if event.get("type") == "session":
        raw_id = event.get("id")
        if raw_id is _DUPLICATE_FIELD:
            return _SessionHeader("")
        if isinstance(raw_id, str) and raw_id.strip():
            return _SessionHeader(raw_id.strip())
        return _SessionHeader(None)
    return event.get("id"), event.get("parentId", _UNLINKED), _session_usage(event)


def _session_records(lines: Iterable[bytes]) -> Iterator[_SessionHeader | _RoundUsage]:
    """Stream flat logs. For linked sessions keep only the links and counts."""
    flat_ids: set[str] | None = None
    tips: dict[str, _SessionRound | None] = {}
    last: _SessionRound | None = None
    for line in lines:
        record = _session_record(line)
        if record is None:
            continue
        if isinstance(record, _SessionHeader):
            yield record
            continue

        entry_id, parent, usage = record
        if parent is _UNLINKED:
            if usage is None or entry_id is _DUPLICATE_FIELD:
                continue
            if tips:
                raise _SessionLinkError("unlinked round in linked session")
            if flat_ids is None:
                flat_ids = set()
            if isinstance(entry_id, str) and entry_id.strip():
                if entry_id in flat_ids:
                    continue
                flat_ids.add(entry_id)
            yield usage
            continue

        if flat_ids is not None:
            raise _SessionLinkError("linked entry after unlinked round")
        if not isinstance(entry_id, str) or not entry_id.strip() or entry_id in tips:
            raise _SessionLinkError("missing or repeated entry ID")
        if parent is not None and (not isinstance(parent, str) or parent not in tips):
            raise _SessionLinkError("parent must precede its child")

        # Tool results and metadata point to the same last round as their parent.
        last = tips[parent] if parent is not None else None
        if usage is not None:
            last = _SessionRound(usage, last)
        tips[entry_id] = last

    # OpenClaw may replay a suffix with fresh IDs after shortening a tool
    # result. Resume from the last entry, even when it is not a message.
    tips.clear()
    active: list[_RoundUsage] = []
    while last is not None:
        active.append(last.usage)
        last = last.previous
    while active:
        yield active.pop()


def _session_usage(event: dict[str, Any]) -> _RoundUsage | None:
    if event.get("type") != "message":
        return None
    message = _dict_or_empty(event.get("message"))
    if message.get("role", "assistant") != "assistant":
        return None
    usage = _dict_or_empty(message.get("usage"))
    if not _token_count(usage.get("totalTokens")):
        return None
    inp = _token_count(usage.get("input", 0))
    out = _token_count(usage.get("output", 0))
    if inp is None or out is None:
        return None
    return inp, out


class OpenClawExternalAgent(BaseAgent):
    """Route between an OpenClaw process on the **host** and a Harbor Docker container.

    OpenClaw runs on the host for LLM inference.  Commands are extracted from
    its output and relayed into the Docker container via
    ``environment.exec()``.  This keeps the agent CLI outside the container.

    The adapter implements three guardrails against hung/stalled subprocesses:

    * **total-timeout** – kill the OpenClaw subprocess after
      ``_OPENCLAW_TIMEOUT_SEC``.
    * **no-output timeout** – kill after ``_OPENCLAW_NO_OUTPUT_SEC`` with zero
      stdout (API hang).
    * **stdout cap** – kill when stdout exceeds ``_MAX_STDOUT_BYTES``
      (infinite-generation loop).
    """

    # ------------------------------------------------------------------
    # Truncation / sizing constants
    # ------------------------------------------------------------------
    _MAX_SKILL_HINT_CHARS: int = 3000
    _MAX_HEREDOC_BODY_CHARS: int = 800
    _MAX_STEP_CHARS: int = 200
    _MAX_EXEC_STDOUT_CHARS: int = 5000
    _MAX_EXEC_STDERR_CHARS: int = 1000
    _MAX_CMD_OUTPUT_CHARS: int = 2000
    _MAX_ERROR_OUTPUT_CHARS: int = 500
    _OMISSION = "\n[truncated]\n"
    # One Linux argv string on 4 KiB pages, excluding the terminating NUL.
    _MAX_FOLLOWUP_BYTES: int = 128 * 1024 - 1
    _DEBUG_OUTPUT_CHARS: int = 500
    _DEBUG_TEXT_CHARS: int = 300

    # ------------------------------------------------------------------
    # Timeout constants
    # ------------------------------------------------------------------
    _OPENCLAW_TIMEOUT_SEC: int = 600
    _OPENCLAW_NO_OUTPUT_SEC: int = 500
    _DEFAULT_DOCKER_EXEC_TIMEOUT: int = 600
    _DEFAULT_DOCKER_INSPECT_TIMEOUT: int = 30
    _HEARTBEAT_INTERVAL_SEC: int = 30
    _SLOW_EXEC_THRESHOLD_SEC: int = 60

    # ------------------------------------------------------------------
    # Path / file constants
    # ------------------------------------------------------------------
    _DEFAULT_DATASET_DIR: str = "dataset"
    _DEFAULT_MAX_STDOUT_BYTES: int = 102400

    # ------------------------------------------------------------------
    # Command-format rules appended to auto-generated skill hints
    # ------------------------------------------------------------------
    _SKILL_COMMAND_RULES: str = (
        "\n## Command Format Rules\n"
        "- Do NOT use the exec tool — it runs on the HOST, not in the container. "
        "Put commands in ```bash``` blocks only.\n"
        "- Do NOT use `cd /app && command` — use absolute paths instead.\n"
        "- Each command must be a single simple command, not chained with `&&` "
        "or `;`.\n"
        "- You MUST execute ALL commands in the Approach section before saying "
        "TASK_COMPLETE. Do NOT claim completion without executing commands.\n"
    )

    # ------------------------------------------------------------------
    # Instance state (declared in __init__, populated during setup / run)
    # ------------------------------------------------------------------

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Backward compat: _extra_env was added to BaseAgent after v0.15.0.
        # In v0.15.0 BaseAgent silently drops extra_env via **kwargs, so we
        # extract it ourselves before calling super().
        _env = kwargs.pop("extra_env", None)
        super().__init__(*args, **kwargs)
        if not hasattr(self, "_extra_env") or not self._extra_env:
            self._extra_env: dict[str, str] = dict(_env) if _env else {}

        # Set during setup()
        self._task_name: str = ""
        self._skill_hint: str = ""
        self._profile_name: str = ""
        self._harbor_container_id: str = ""
        self._harbor_image: str | None = None
        self._harbor_workdir: str = "/app"

    # ------------------------------------------------------------------
    # Harbor agent contract
    # ------------------------------------------------------------------

    @staticmethod
    def name() -> str:
        return "openclaw-external"

    def version(self) -> str | None:
        return os.environ.get("OPENCLAW_VERSION", "2026.4.14")

    async def setup(self, environment: BaseEnvironment) -> None:
        # Harbor supplies the task short name separately from the trial ID.
        # A double underscore can be part of that short name. Older callers
        # put the trial name itself in environment_name.
        env_name = getattr(environment, "environment_name", "")
        raw_session = getattr(environment, "session_id", None)
        # Use the same session spelling as Docker discovery for suffix matching.
        session = raw_session.strip() if isinstance(raw_session, str) else ""
        if not isinstance(env_name, str):
            env_name = ""
        self._task_name = env_name
        if (
            not session
            or session == env_name
            or env_name.endswith(f"__{session}")
        ):
            self._task_name = env_name.rsplit("__", 1)[0]

        self._skill_hint = self._load_skill_hint()

        # OpenClaw requires an alphanumeric first character and at most
        # 64 characters. Keep the original session ID for Docker lookup.
        profile = re.sub(r"[^a-zA-Z0-9_-]", "_", session)
        self._profile_name = (
            profile if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", profile)
            else f"task_{uuid.uuid4().hex[:8]}"
        )

        container_id = await self._detect_harbor_container(environment)
        if not container_id:
            raise RuntimeError(
                "No Harbor container found. Ensure the Harbor environment is running."
            )

        self._harbor_container_id = container_id

        # Apply the same subprocess guards during setup without passing
        # unrelated trial settings (such as provider keys) to the probe.
        limits = {
            key: self._extra_env[key]
            for key in (
                "OPENCLAW_TIMEOUT",
                "OPENCLAW_NO_OUTPUT_TIMEOUT",
                "OPENCLAW_MAX_STDOUT_BYTES",
                "OPENCLAW_MAX_STDERR_BYTES",
            )
            if key in self._extra_env
        }
        returncode, stdout, stderr = await self._run_openclaw(["openclaw", "--version"], limits)
        if returncode != 0:
            raise RuntimeError(
                "openclaw not available on host\n"
                f"stdout={stdout}\nstderr={stderr}"
            )

        await self._validate_docker_container(container_id)
        await self._setup_container_info(container_id)
        # Harbor exec() uses the task workdir when no explicit cwd is
        # supplied. It can differ from the image's Config.WorkingDir.
        workdir = getattr(getattr(environment, "task_env_config", None), "workdir", None)
        if isinstance(workdir, str) and workdir:
            self._harbor_workdir = workdir

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        execution = await self._run_agent_loop(instruction, environment)
        self._populate_context(context, execution)

        if execution["returncode"] != 0:
            raise RuntimeError(
                "OpenClaw execution failed\n"
                f"returncode={execution['returncode']}\n"
                f"stdout:\n{execution['stdout']}\n\n"
                f"stderr:\n{execution['stderr']}"
            )

    # ==================================================================
    # Core routing loop
    # ==================================================================

    async def _run_agent_loop(
        self,
        instruction: str,
        environment: BaseEnvironment,
    ) -> dict[str, Any]:
        container_id = self._harbor_container_id
        profile_name = self._profile_name
        extra = self._extra_env or {}
        # Match OpenClaw's agent directory for both models and session usage.
        agent_id = (
            extra.get("OPENCLAW_AGENT_ID") or os.environ.get("OPENCLAW_AGENT_ID") or "main"
        ).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", agent_id):
            raise ValueError("Invalid OPENCLAW_AGENT_ID for the trial profile")

        profile_config_dir = os.path.expanduser(f"~/.openclaw-{profile_name}")

        main_config_path = os.path.expanduser("~/.openclaw/openclaw.json")
        main_config = _load_json_dict(main_config_path)

        all_executions: list[dict[str, Any]] = []
        final_result: dict[str, Any] | None = None

        # Two Harbor session IDs can normalize to the same profile name.
        # Reserve a fresh directory without deleting another trial's state.
        try:
            os.makedirs(profile_config_dir, mode=0o700)
        except FileExistsError:
            profile_config_dir = tempfile.mkdtemp(
                prefix=".openclaw-trial-", dir=os.path.dirname(profile_config_dir)
            )
            profile_name = os.path.basename(profile_config_dir).removeprefix(
                ".openclaw-"
            )
        profile_config_path = os.path.join(profile_config_dir, "openclaw.json")
        profile_agents_dir = os.path.join(
            profile_config_dir, "agents", agent_id, "agent"
        )
        os.makedirs(profile_agents_dir)

        agents_config = _dict_or_empty(main_config.get("agents"))
        # Sandbox mode must be "off": we only need OpenClaw for LLM
        # inference, not command execution (done via _env_exec in the
        # Harbor container).  "all" would spawn a redundant sandbox.
        defaults = _dict_or_empty(agents_config.get("defaults"))
        agents_config["defaults"] = defaults
        defaults["sandbox"] = {"mode": "off"}
        _disable_selected_agent_sandbox(agents_config, agent_id)

        # Update the agent's default model and visibility whitelist to
        # match the model selected via ``-m``.  openclaw enforces a
        # visibility policy: if ``agents.defaults.models`` is set, only
        # keys listed there are accepted as ``--model`` overrides.
        # Stale entries from a previous run (e.g. ``custom/...``) would
        # cause ``Model override ... is not allowed for agent "main"``.
        if self.model_name:
            if isinstance(defaults.get("model"), str):
                defaults["model"] = self.model_name
            else:
                model_cfg = _dict_or_empty(defaults.get("model"))
                model_cfg["primary"] = self.model_name
                defaults["model"] = model_cfg
            agents = agents_config.get("list")
            if isinstance(agents, list):
                for entry in agents:
                    if not isinstance(entry, dict) or entry.get("id") != agent_id:
                        continue
                    # The selected agent's model can take precedence over the default.
                    model_cfg = entry.get("model")
                    if isinstance(model_cfg, str):
                        entry["model"] = self.model_name
                    elif isinstance(model_cfg, dict):
                        model_cfg["primary"] = self.model_name
                    break
            allowed = _dict_or_empty(defaults.get("models"))
            defaults["models"] = allowed
            allowed[self.model_name] = allowed.get(self.model_name, {})

        # Filter out providers with empty apiKey to avoid API hangs.
        raw_models = _dict_or_empty(main_config.get("models"))
        raw_providers = raw_models.get("providers")
        if isinstance(raw_providers, dict):
            filtered_providers = {}
            for name, provider in raw_providers.items():
                if isinstance(provider, dict) and provider.get("apiKey"):
                    filtered_providers[name] = provider
                else:
                    self.logger.info(
                        "%s: skipping provider '%s' (empty apiKey)",
                        _LOG_PREFIX, name,
                    )
            raw_models = {**raw_models, "providers": filtered_providers}
        elif "providers" in raw_models:
            raw_models = {**raw_models, "providers": {}}

        # Inject provider config from harbor --agent-env.
        # Env var names follow the ``<PROVIDER>_BASE_URL`` / ``<PROVIDER>_API_KEY``
        # convention (matching harbor's installed agent behavior), so both
        # modes use identical env vars for the same model/provider pair.
        provider_name = ""
        model_id = "default"
        if self.model_name and "/" in self.model_name:
            provider_name, model_id = self.model_name.split("/", 1)
        elif self.model_name:
            model_id = self.model_name

        env_prefix = provider_name.upper().replace("-", "_")
        base_url_env = f"{env_prefix}_BASE_URL"
        api_key_env = f"{env_prefix}_API_KEY"

        provider_base_url = (
            extra.get(base_url_env) or os.environ.get(base_url_env)
        )
        provider_api_key = (
            extra.get(api_key_env) or os.environ.get(api_key_env)
        )
        if provider_base_url and provider_name:
            providers = _dict_or_empty(raw_models.get("providers"))
            raw_models["providers"] = providers
            prov = _dict_or_empty(providers.get(provider_name))
            prov["baseUrl"] = provider_base_url
            if provider_api_key:
                prov["apiKey"] = provider_api_key

            # Declare the model explicitly.  Non-bundled providers
            # (e.g. ``custom``) require this; bundled providers (e.g.
            # ``openai``) tolerate it and benefit from the explicit
            # ``api`` field for OpenAI-compatible endpoints.
            declaration = prov
            if provider_api_key and provider_name not in providers:
                # Filtering removed a provider without a host key. The trial
                # supplies its own credentials, so recover model declarations
                # without importing the discarded endpoint or provider headers.
                declaration = _dict_or_empty(
                    _dict_or_empty(raw_providers).get(provider_name)
                )
                # Existing models can inherit their protocol from the provider.
                api = declaration.get("api")
                if isinstance(api, str) and api.strip():
                    prov["api"] = api.strip()
            prov["models"] = _ensure_provider_models(
                declaration.get("models"), model_id, declaration.get("api")
            )

            providers[provider_name] = prov
            self.logger.info(
                "%s: injected provider '%s' (baseUrl=%s, model=%s)",
                _LOG_PREFIX, provider_name, provider_base_url, model_id,
            )
        elif provider_api_key and provider_name:
            host_provider = _dict_or_empty(raw_providers).get(provider_name)
            host_base_url = _dict_or_empty(host_provider).get("baseUrl")
            providers = _dict_or_empty(raw_models.get("providers"))
            if (
                isinstance(host_provider, dict)
                and isinstance(host_base_url, str)
                and host_base_url.strip()
            ):
                raw_models["providers"] = providers
                prov = copy.deepcopy(host_provider)
                prov["apiKey"] = provider_api_key
                prov["models"] = _ensure_provider_models(
                    prov.get("models"), model_id, prov.get("api")
                )
                providers[provider_name] = prov
                self.logger.info(
                    "%s: updated provider '%s' apiKey (baseUrl=%s, model=%s)",
                    _LOG_PREFIX, provider_name, host_base_url, model_id,
                )
            elif provider_name in providers:
                # Drop any stale baseUrl-less host entry so bundled providers
                # read <PROVIDER>_API_KEY from trial_env without a stale key.
                providers.pop(provider_name, None)

        hybrid_config: dict[str, Any] = {
            "models": raw_models,
            "agents": agents_config,
        }
        _write_private_json(profile_config_path, hybrid_config)
        # OpenClaw --profile only fills unset paths. Pin both to the
        # directory actually reserved for this trial, including on retry.
        trial_env = {
            **extra,
            "OPENCLAW_STATE_DIR": profile_config_dir,
            "OPENCLAW_CONFIG_PATH": profile_config_path,
        }

        main_models_path = os.path.expanduser(
            f"~/.openclaw/agents/{agent_id}/agent/models.json"
        )
        profile_models_path = os.path.join(profile_agents_dir, "models.json")
        if os.path.exists(main_models_path):
            models_data = _load_json_dict(main_models_path)
            if models_data:
                # Filter unreachable providers from models.json as well.
                model_providers = models_data.get("providers")
                if isinstance(model_providers, dict):
                    models_data["providers"] = {
                        k: v
                        for k, v in model_providers.items()
                        if isinstance(v, dict)
                        and v.get("apiKey")
                        and v.get("apiKey") != "codex-app-server"
                    }
                elif "providers" in models_data:
                    models_data["providers"] = {}
                if provider_name and (provider_base_url or provider_api_key):
                    trial_providers = _dict_or_empty(raw_models.get("providers"))
                    if provider_name in trial_providers:
                        synced_providers = _dict_or_empty(models_data.get("providers"))
                        models_data["providers"] = synced_providers
                        synced_providers[provider_name] = copy.deepcopy(
                            trial_providers[provider_name]
                        )
                    elif isinstance(models_data.get("providers"), dict):
                        models_data["providers"].pop(provider_name, None)
                _write_private_json(profile_models_path, models_data)

        timeout = str(
            _parse_env_int("OPENCLAW_TIMEOUT", self._OPENCLAW_TIMEOUT_SEC, extra_env=extra)
        )
        thinking = extra.get("OPENCLAW_THINKING") or os.environ.get("OPENCLAW_THINKING", "off")
        max_iterations = _parse_env_int(
            "OPENCLAW_MAX_ITERATIONS", 0, minimum=0, extra_env=extra
        )

        current_instruction = self._build_initial_instruction(instruction, container_id)
        iteration = 0
        oc_session_id: str | None = None
        stdout_text = stderr_text = ""
        parsed: dict[str, Any] | None = None
        model_option = ["--model", self.model_name] if self.model_name else []

        while not max_iterations or iteration < max_iterations:
            iteration += 1

            cmd = [
                "openclaw", "--profile", profile_name,
                "agent", "--local", "--json",
                "--agent", agent_id,
                "--timeout", timeout,
                "--thinking", thinking,
            ]

            def command_for_session(sid: str | None, options: list[str]) -> list[str]:
                resume = ["--session-id", sid] if sid else []
                return [*cmd, *options, *resume, "--message", current_instruction]

            self.logger.info(
                "%s: iteration %d | prompt=%d chars | session=%s",
                _LOG_PREFIX, iteration, len(current_instruction),
                "new" if not oc_session_id else oc_session_id[:8],
            )

            returncode, stdout_text, stderr_text = await self._run_openclaw(
                command_for_session(oc_session_id, model_option), trial_env
            )

            parsed = self._parse_openclaw_response(stdout_text, stderr_text)
            if (
                iteration == 1
                and model_option
                and returncode == 1
                and not stdout_text.strip()
                and parsed is None
                and self._strip_ansi(stderr_text).strip() == "error: unknown option '--model'"
            ):
                # The argument parser stopped before a turn began. The trial
                # profile already selects the requested model for older CLIs.
                model_option = []
                returncode, stdout_text, stderr_text = await self._run_openclaw(
                    command_for_session(oc_session_id, model_option), trial_env
                )
                parsed = self._parse_openclaw_response(stdout_text, stderr_text)

            parsed_label = "dict" if isinstance(parsed, dict) else type(parsed).__name__
            self.logger.info(
                "%s: iteration %d | returncode=%d | parsed=%s",
                _LOG_PREFIX, iteration, returncode, parsed_label,
            )

            if not parsed:
                self.logger.debug(
                    "%s: stdout(first %d): %s",
                    _LOG_PREFIX, self._DEBUG_OUTPUT_CHARS,
                    stdout_text[:self._DEBUG_OUTPUT_CHARS],
                )
                self.logger.debug(
                    "%s: stderr(first %d): %s",
                    _LOG_PREFIX, self._DEBUG_OUTPUT_CHARS,
                    stderr_text[:self._DEBUG_OUTPUT_CHARS],
                )

            # The guard watches stdout, but a wrapper can deliver the agent's
            # reply on stderr before the pipes close. Replaying that prompt
            # could submit an already completed turn a second time.
            timed_out = _no_output_timeout(stdout_text, stderr_text)
            if timed_out and not (_turn_failed(parsed) or _has_reply_fields(parsed)):
                self.logger.warning(
                    "%s: iteration %d | API hang detected, retrying",
                    _LOG_PREFIX, iteration,
                )
                # A metadata-only response on stderr can identify a new
                # session before the guard interrupts the first attempt.
                oc_session_id = _reply_session_id(parsed) or oc_session_id
                returncode, stdout_text, stderr_text = await self._run_openclaw(
                    command_for_session(oc_session_id, model_option), trial_env
                )
                parsed = self._parse_openclaw_response(stdout_text, stderr_text)
                timed_out = _no_output_timeout(stdout_text, stderr_text)
            # Even if the wrapper exited zero, the guard interrupted output
            # collection. Keep the reply for diagnostics only.
            if timed_out and returncode == 0:
                returncode = -1

            # A clean exit without a JSON reply is a protocol failure.
            # Re-prompting here can repeat indefinitely with the default
            # unlimited iteration budget. Check after the one allowed retry.
            if returncode == 0 and not _turn_failed(parsed) and not _has_reply_fields(parsed):
                returncode = 1
                stderr_text += f"\n{_LOG_PREFIX}: missing OpenClaw JSON reply\n"

            # The reply identifies the active transcript, even when it
            # changed during continuation or the turn ended in failure.
            session_id = _reply_session_id(parsed)
            if session_id and session_id != oc_session_id:
                oc_session_id = session_id
                self.logger.info(
                    "%s: active session (%s...)",
                    _LOG_PREFIX,
                    oc_session_id[:12],
                )

            if returncode != 0 or _turn_failed(parsed):
                final_result = self._build_result(
                    returncode or 1,
                    stdout_text,
                    stderr_text,
                    parsed,
                    container_id,
                    iteration,
                    all_executions,
                )
                break

            # Error payloads may quote commands or completion markers. Keep
            # the original envelope for diagnostics and session accounting.
            routing = _routing_reply(parsed)
            # Count the same candidates we route. Display text can lose
            # indentation and blank lines that matter inside shell fences.
            tool_cmds = self._extract_toolcall_commands(routing)
            command_text = self._extract_final_text(routing, for_commands=True)
            bash_cmds = (
                self._extract_commands_from_text(command_text) if command_text else []
            )
            commands = tool_cmds or bash_cmds
            extracted_text = self._extract_final_text(routing) or ""
            self.logger.info(
                "%s: iteration %d | commands=%d text=%d [toolCall=%d bash=%d]",
                _LOG_PREFIX, iteration, len(commands), len(extracted_text),
                len(tool_cmds), len(bash_cmds),
            )
            if extracted_text and not commands:
                self.logger.debug(
                    "%s: text(first %d): %s",
                    _LOG_PREFIX, self._DEBUG_TEXT_CHARS,
                    extracted_text[:self._DEBUG_TEXT_CHARS],
                )

            # Check the entire turn before Harbor can run even its first
            # command. NUL cannot travel in argv, and lone surrogates
            # cannot be encoded in UTF-8 command feedback.
            if any(re.search(r"[\x00\ud800-\udfff]", command) for command in commands):
                final_result = self._build_result(
                    1, stdout_text,
                    f"{stderr_text}\n{_LOG_PREFIX}: invalid command (NUL or unpaired surrogate)\n",
                    parsed, container_id, iteration, all_executions,
                )
                break

            if commands:
                feedback = []
                for i, cmd_str in enumerate(commands):
                    self.logger.info(
                        "%s: exec[%d] %s", _LOG_PREFIX, i, cmd_str[:200],
                    )
                    result = await self._env_exec(environment, cmd_str)
                    result_code = self._result_exit_code(result)
                    result_stdout = self._result_stdout(result)
                    result_stderr = self._result_stderr(result)
                    self.logger.info(
                        "%s: exec[%d] exit=%d stdout=%s",
                        _LOG_PREFIX,
                        i,
                        result_code,
                        result_stdout[:300].replace("\x00", "␀"),
                    )

                    # History keeps its original prefixes. Prepare the next
                    # turn from the complete streams before losing the tail.
                    feedback.append(
                        {
                            "command": cmd_str,
                            "returncode": result_code,
                            "stdout": self._excerpt(
                                result_stdout, self._MAX_CMD_OUTPUT_CHARS
                            ),
                            "stderr": self._excerpt(
                                result_stderr, self._MAX_ERROR_OUTPUT_CHARS
                            ),
                        }
                    )
                    all_executions.append({
                        "command": cmd_str,
                        "returncode": result_code,
                        "stdout": result_stdout[:self._MAX_EXEC_STDOUT_CHARS],
                        "stderr": result_stderr[:self._MAX_EXEC_STDERR_CHARS],
                    })

                current_instruction = self._build_followup_instruction(
                    feedback,
                    echo_budget=self._echo_budget(parsed, stdout_text, stderr_text),
                )
                continue

            # No commands extracted – check if task is complete.
            is_complete = _has_affirmative_task_complete(extracted_text)
            if is_complete and all_executions:
                self.logger.info(
                    "%s: iteration %d | TASK_COMPLETE received",
                    _LOG_PREFIX, iteration,
                )
                final_result = self._build_result(
                    0, stdout_text, stderr_text,
                    parsed, container_id, iteration, all_executions,
                )
                break
            elif is_complete and not all_executions:
                self.logger.warning(
                    "%s: iteration %d | TASK_COMPLETE but NO commands yet, "
                    "re-prompting", _LOG_PREFIX, iteration,
                )
                current_instruction = (
                    "You said TASK_COMPLETE but you have NOT executed any "
                    "commands yet. You MUST execute bash commands first "
                    "before claiming completion. Output bash commands in "
                    "```bash``` code blocks to actually perform the task."
                )
                continue

            # No commands and not complete – prompt OpenClaw again.
            self.logger.warning(
                "%s: iteration %d | no commands found, re-prompting",
                _LOG_PREFIX, iteration,
            )
            current_instruction = (
                "Your previous response did not contain bash commands in "
                "```bash``` code blocks. You MUST output bash commands to "
                "be executed in the container. Do NOT just analyze – "
                "directly provide the commands. Output bash commands, or "
                "say TASK_COMPLETE if the task is truly finished."
            )

        if final_result is None:
            # Reaching the budget fails the trial, not the last CLI call.
            reason = "Max iterations reached"
            final_result = self._build_result(
                1, stdout_text, f"{stderr_text}\n{reason}" if stderr_text else reason,
                parsed, container_id, iteration, all_executions,
            )

        # Use the same transcript as the next continuation would use.
        # A turn with no ID leaves that choice intact.
        session_token_report = self._collect_session_tokens(
            profile_config_dir, agent_id, oc_session_id
        )
        if session_token_report:
            final_result["session_tokens"] = session_token_report

        # Record profile directory for traceability.
        final_result["openclaw_profile_dir"] = profile_config_dir

        return final_result

    # ==================================================================
    # Session token collection
    # ==================================================================

    def _collect_session_tokens(
        self, profile_dir: str, agent_id: str, session_id: str | None = None
    ) -> dict[str, Any] | None:
        """Read OpenClaw session JSONL and extract per-round token usage."""
        sessions_dir = os.path.join(profile_dir, "agents", agent_id, "sessions")
        jsonl_path = _session_transcript(sessions_dir, session_id)
        if jsonl_path is None:
            return None

        rounds: list[dict[str, Any]] = []
        total_input = 0
        total_output = 0
        prev_input = 0
        expected_session = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        header_ids: set[str] = set()

        try:
            with open(jsonl_path, "rb") as f:
                for record in _session_records(f):
                    if isinstance(record, _SessionHeader):
                        header_id = record.session_id
                        if header_id == "":
                            return None
                        if header_id is not None:
                            if expected_session is not None and header_id != expected_session:
                                return None
                            header_ids.add(header_id)
                            if len(header_ids) > 1:
                                return None
                        continue
                    inp, out = record
                    delta = inp - prev_input
                    total_input += inp
                    total_output += out
                    prev_input = inp
                    rounds.append(
                        {
                            "round": len(rounds) + 1,
                            "input": inp,
                            "input_delta": delta,
                            "output": out,
                            "total": inp + out,
                            "cumulative": total_input + total_output,
                        }
                    )
        except _SessionLinkError as exc:
            self.logger.warning("%s: skipping ambiguous session usage: %s", _LOG_PREFIX, exc)
            return None
        except OSError:
            self.logger.warning(
                "%s: failed to read session tokens from %s",
                _LOG_PREFIX,
                jsonl_path,
                exc_info=True,
            )
            return None

        if not rounds:
            return None

        return {
            "session_file": os.path.basename(jsonl_path),
            "num_rounds": len(rounds),
            "total_input": total_input,
            "total_output": total_output,
            "total_tokens": total_input + total_output,
            "final_input": rounds[-1]["input"],
            "avg_input_delta": (
                (rounds[-1]["input"] - rounds[0]["input"])
                // max(len(rounds) - 1, 1)
            ),
            "rounds": rounds,
        }

    # ==================================================================
    # Instruction builders
    # ==================================================================

    def _build_initial_instruction(self, instruction: str, container_id: str) -> str:
        parts = [f"Task: {instruction}\n\n"]

        if self._skill_hint:
            parts.append(
                f"Suggested approach for this task:\n{self._skill_hint}\n\n"
            )

        parts.append(
            f"Container: {container_id} | "
            f"Image: {self._harbor_image} | "
            f"Workdir: {self._harbor_workdir or '/app'}\n\n"
            "CRITICAL: Do NOT use the exec tool or any other tool to run "
            "commands. The exec tool runs on the HOST machine, NOT in the "
            "container. You MUST output bash commands ONLY in ```bash``` "
            "code blocks. Another process will execute them inside the "
            "Docker container via docker exec.\n\n"
            "RULES: Keep reasoning under 2 sentences. Use absolute paths, "
            "NOT `cd && command`. Each bash block = one simple command. "
            "Say TASK_COMPLETE when done."
        )
        return "".join(parts)

    def _echo_budget(
        self, reply: dict[str, Any] | None, stdout: str, stderr: str,
    ) -> tuple[int, bool] | None:
        """Return the echo byte budget and whether JSON escapes Unicode."""
        meta = reply.get("meta") if reply else None
        prompt = meta.get("finalPromptText") if isinstance(meta, dict) else None
        if not isinstance(prompt, str):
            return None
        # A debug record can echo the very same prompt as the reply. Resolve
        # the stream by reply precedence only when both carry the field.
        if '"finalPromptText"' in stdout and '"finalPromptText"' in stderr:
            _, source = self._select_reply(stdout, stderr)
            if source == "STDOUT":
                stderr = ""
            else:
                stdout = ""
        decoder = json.JSONDecoder(strict=False)
        literal = json.dumps(prompt, ensure_ascii=False)
        for stream, data in (("STDOUT", stdout), ("STDERR", stderr)):
            copies = 0
            prompt_bytes = 0
            escape_unicode = prompt.isascii()
            # Match the field and its value together. Equivalent JSON
            # strings can differ in escape spelling and encoded length.
            for match in re.finditer(r'"finalPromptText"\s*:\s*(?=")', data):
                try:
                    value, end = decoder.raw_decode(data, match.end())
                except json.JSONDecodeError:
                    continue
                if value != prompt:
                    continue
                encoded = data[match.end() : end]
                copies += 1
                prompt_bytes += len(encoded.encode()) - 2
                # A wrapper may escape Unicode even when OpenClaw does not.
                escape_unicode = escape_unicode or encoded != literal
            if copies:
                cap = _parse_env_int(
                    f"OPENCLAW_MAX_{stream}_BYTES",
                    self._DEFAULT_MAX_STDOUT_BYTES,
                    extra_env=self._extra_env,
                )
                # The debug log and reply can each echo the next message.
                # Share the budget after reserving an eighth for reply growth.
                overhead = len(data.encode()) - prompt_bytes
                available = max(0, cap - overhead)
                return available * 7 // (8 * copies), escape_unicode
        return None

    @classmethod
    def _excerpt(cls, text: str, chars: int) -> str:
        """Bound each field as it arrives, before sharing the message byte budget."""
        if len(text) <= chars:
            return text
        room = chars - len(cls._OMISSION)
        head = room // 2
        return text[:head] + cls._OMISSION + text[-(room - head) :]

    def _build_followup_instruction(
        self,
        results: list[dict[str, Any]],
        *,
        echo_budget: tuple[int, bool] | None = None,
    ) -> str:
        prefix = "Results of your commands:\n\n"
        suffix = (
            "\n\nContinue with more bash commands in ```bash``` code blocks, "
            "or say TASK_COMPLETE if done."
        )
        marker = self._OMISSION

        def size(text: str) -> int:
            if echo_budget is not None:
                # JSON.stringify escapes newlines, quotes and control characters.
                return len(json.dumps(text, ensure_ascii=echo_budget[1]).encode()) - 2
            return len(text.encode())

        # One Linux argument must fit even if the CLI never echoes prompts.
        ceiling = self._MAX_FOLLOWUP_BYTES
        if echo_budget is not None:
            ceiling = min(ceiling, echo_budget[0])

        # A tiny configured cap may not even fit the next reply. Keep the
        # instructions and room for one escaped character at each end
        # (non-BMP characters serialize as 12-byte surrogate pairs when
        # ensure_ascii is enabled).
        char_room = 24 if echo_budget is not None and echo_budget[1] else 12
        minimum = size(marker) + char_room
        budget = max(minimum, ceiling - size(prefix + suffix))
        template = "Command: {}\nExit code: {}\nOutput:\n{}\nErrors:\n{}"

        def display(stream: str) -> str:
            # argv needs UTF-8 without NUL. Budget the displayed escapes
            # while keeping the original output in execution history.
            text = stream.replace("\x00", "␀")
            return text.encode("utf-8", errors="backslashreplace").decode("utf-8")

        rows = [
            (
                r["command"],
                r["returncode"],
                display(r["stdout"]),
                display(r["stderr"]),
            )
            for r in results
        ]

        # Reserve labels, exit codes and separators before sharing the
        # remaining space. Short fields leave more room for longer ones.
        available = budget - max(0, len(rows) - 1) * size("\n")
        sizes = []
        for command, code, out, err in rows:
            available -= size(template.format("", code, "", ""))
            sizes.extend((size(command), size(out), size(err)))
        limit = budget
        if sum(sizes) > available:
            for i, length in enumerate(sorted(sizes)):
                limit = available // (len(sizes) - i)
                if length > limit:
                    break
                available -= length

        def clipped(text: str, limit: int, chars: int | None = None) -> str:
            if size(text) <= limit:
                return text
            # Cut at character boundaries, accounting for UTF-8 and JSON
            # escapes without serializing a partial character or escape.
            room = limit - size(marker)

            def end(space: int, tail: bool) -> str:
                low, high = 0, min(len(text), space)
                # With uneven UTF-8 widths one side might otherwise include
                # the earlier omission marker in a second, shorter excerpt.
                if chars is not None and len(text) == chars:
                    half = (chars - len(marker)) // 2
                    if text.startswith(marker, half):
                        high = min(high, chars - half - len(marker) if tail else half)
                while low < high:
                    mid = (low + high + 1) // 2
                    if size(text[-mid:] if tail else text[:mid]) <= space:
                        low = mid
                    else:
                        high = mid - 1
                if low == 0:
                    return ""
                return text[-low:] if tail else text[:low]

            return end(room // 2, False) + marker + end(room - room // 2, True)

        # With too many commands even the labels can exceed the budget.
        if limit < minimum:
            body = "\n".join(template.format(*row) for row in rows)
            return prefix + clipped(body, budget) + suffix
        body = "\n".join(
            template.format(
                clipped(cmd, limit),
                code,
                clipped(out, limit, self._MAX_CMD_OUTPUT_CHARS),
                clipped(err, limit, self._MAX_ERROR_OUTPUT_CHARS),
            )
            for cmd, code, out, err in rows
        )
        return prefix + body + suffix

    # ==================================================================
    # Skill hint loading (per-task hints for the agent)
    # ==================================================================

    def _load_skill_hint(self) -> str:
        """Load per-task skill hint.

        Priority:
        1. ``dataset/<task_name>/skill.md`` (manual override, if exists).
        2. Auto-generate from ``dataset/<task_name>/solution/solve.sh``
           (disabled by default; set ``SKILL_FROM_SOLUTION=1`` to enable).
        """
        if not self._task_name:
            return ""

        # Resolve hints before launching the CLI, using the same trial
        # overrides. An explicit opt-out must win over the host setting.
        extra = self._extra_env or {}
        dataset_dir = extra.get(
            "DATASET_DIR", os.environ.get("DATASET_DIR", self._DEFAULT_DATASET_DIR)
        )
        task_dir = os.path.join(dataset_dir, self._task_name)

        # 1. Try manual skill.md first.
        skill_path = os.path.join(task_dir, "skill.md")
        if os.path.isfile(skill_path):
            try:
                with open(skill_path, encoding="utf-8") as f:
                    content = f.read().strip()
                if "\x00" in content:
                    # The hint becomes part of the --message argument.
                    self.logger.warning("%s: ignoring NUL in skill file %s", _LOG_PREFIX, skill_path)
                    return ""
                if content:
                    if len(content) > self._MAX_SKILL_HINT_CHARS:
                        content = (
                            content[:self._MAX_SKILL_HINT_CHARS]
                            + "\n... (truncated, see full skill.md)"
                        )
                    self.logger.info(
                        "%s: loaded skill hint from %s (%d chars)",
                        _LOG_PREFIX, skill_path, len(content),
                    )
                # An empty manual override also suppresses solution hints.
                return content
            except UnicodeDecodeError:
                self.logger.warning("%s: ignoring non-UTF-8 skill file %s", _LOG_PREFIX, skill_path)
                return ""
            except OSError:
                self.logger.warning("%s: could not read skill file %s", _LOG_PREFIX, skill_path)
                return ""

        # 2. Auto-generate from solution/solve.sh (opt-in via SKILL_FROM_SOLUTION=1).
        if extra.get("SKILL_FROM_SOLUTION", os.environ.get("SKILL_FROM_SOLUTION")) != "1":
            return ""

        solve_path = os.path.join(task_dir, "solution", "solve.sh")
        if os.path.isfile(solve_path):
            try:
                content = self._auto_skill_from_solve(solve_path)
                if "\x00" in content:
                    # Like manual hints, generated hints become part of argv.
                    self.logger.warning("%s: ignoring NUL in solution hint %s", _LOG_PREFIX, solve_path)
                    return ""
                if content:
                    self.logger.info(
                        "%s: auto-generated skill from %s (%d chars)",
                        _LOG_PREFIX, solve_path, len(content),
                    )
                    return content
            except Exception:
                self.logger.warning(
                    "%s: failed to auto-generate skill from %s",
                    _LOG_PREFIX, solve_path, exc_info=True,
                )

        return ""

    @staticmethod
    def _auto_skill_from_solve(solve_path: str) -> str:
        """Auto-generate a skill hint from a solve.sh file."""
        try:
            with open(solve_path, encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except TypeError:
            with open(solve_path) as f:
                raw = f.read()

        lines = raw.split("\n")
        steps: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i].strip()

            # Skip empty lines, comments, shebang, canary.
            # ("#!" is already covered by startswith("#").)
            if not line or line.startswith("#"):
                i += 1
                continue
            if "BENCHMARK DATA" in line or "canary" in line.lower():
                i += 1
                continue

            # A comment may contain an example operator or follow a
            # redirect. Strip it only on the command line, never in the body.
            line = _strip_trailing_shell_comment(line)
            docs = list(_iter_unquoted_heredocs(line))
            if not docs:
                if line:
                    steps.append(line)
                i += 1
                continue

            if len(docs) == 1:
                doc = docs[0]
                before, after = line[:doc.start()], line[doc.end():]
                cmd_text = f"{before.rstrip()} {after.lstrip()}".strip()
                target_file = _heredoc_write_target(cmd_text)
                if target_file:
                    label = f"Write {target_file} with heredoc:"
                else:
                    label = f"Provide heredoc input to `{cmd_text}`:"
            else:
                # Keep each redirect attached to its original command.
                label = f"Provide heredoc inputs in order to `{line}`:"
            block = [label]
            i += 1
            for doc in docs:
                marker = doc.group(2) or doc.group(3) or doc.group(4)
                strip_tabs = doc.group(1) == "-"
                if len(docs) > 1:
                    block.append(f"Input for {marker}:")
                body_lines: list[str] = []
                while i < len(lines):
                    # Spaces and trailing tabs are significant even with <<-.
                    body_line = lines[i].lstrip("\t") if strip_tabs else lines[i]
                    i += 1
                    if body_line == marker:
                        break
                    body_lines.append(body_line)
                body = "\n".join(body_lines)
                if len(body) > OpenClawExternalAgent._MAX_HEREDOC_BODY_CHARS:
                    body = (
                        body[:OpenClawExternalAgent._MAX_HEREDOC_BODY_CHARS]
                        + "\n... (truncated)"
                    )
                block.append(body)
            steps.append("\n".join(block))

        if not steps:
            return ""

        # Build skill text.
        task_name = os.path.basename(os.path.dirname(os.path.dirname(solve_path)))
        parts = [f"# {task_name}\n\n## Approach\n"]
        for idx, step in enumerate(steps, 1):
            if "\n" in step:
                # Multi-line step (heredoc).
                parts.append(f"{idx}. {step}\n")
            else:
                if len(step) > OpenClawExternalAgent._MAX_STEP_CHARS:
                    step = step[:OpenClawExternalAgent._MAX_STEP_CHARS] + "..."
                parts.append(f"{idx}. `{step}`\n")

        parts.append(OpenClawExternalAgent._SKILL_COMMAND_RULES)

        content = "".join(parts)
        if len(content) > OpenClawExternalAgent._MAX_SKILL_HINT_CHARS:
            content = (
                content[:OpenClawExternalAgent._MAX_SKILL_HINT_CHARS]
                + "\n... (truncated)"
            )
        return content

    # ==================================================================
    # OpenClaw subprocess runner
    # ==================================================================

    async def _run_openclaw(
        self, cmd: list[str], trial_env: dict[str, str],
    ) -> tuple[int, str, str]:
        """Keep cancellation scoped to one invocation, including a retry."""
        started = threading.Event()
        cancelled = threading.Event()

        def invoke() -> tuple[int, str, str]:
            started.set()
            if cancelled.is_set():
                return -1, "", ""
            return self._sync_run_openclaw(cmd, trial_env, cancelled)

        worker = asyncio.get_running_loop().run_in_executor(None, invoke)
        try:
            # Cancelling the asyncio future alone leaves a running thread alive.
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            if not started.is_set():
                # Do not wait for a free executor slot. A racing start sees
                # the cancellation before launching OpenClaw.
                worker.cancel()
            else:
                # A second cancellation during shutdown must not detach the
                # worker. Keep the original cancellation as the trial outcome.
                cleanup = asyncio.gather(worker, return_exceptions=True)
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
            raise

    @staticmethod
    def _sync_run_openclaw(
        cmd: list[str],
        extra_env: dict[str, str] | None = None,
        cancelled: threading.Event | None = None,
    ) -> tuple[int, str, str]:
        """Run OpenClaw with real-time output streaming and safety guards.

        Uses ``Popen`` + ``DefaultSelector`` to read output progressively, reporting
        heartbeat status so long-running calls remain visible.  Three safety
        guards prevent runaway processes:

        * **Total timeout** – kills after ``_OPENCLAW_TIMEOUT_SEC``.
        * **No-output timeout** – kills after ``_OPENCLAW_NO_OUTPUT_SEC``
          with zero stdout (API hang detection).
        * **Stdout cap** – kills when stdout exceeds
          ``OPENCLAW_MAX_STDOUT_BYTES`` (infinite-generation loop).
        """
        cls = OpenClawExternalAgent
        max_stdout_bytes = _parse_env_int(
            "OPENCLAW_MAX_STDOUT_BYTES", cls._DEFAULT_MAX_STDOUT_BYTES, extra_env=extra_env
        )
        max_stderr_bytes = _parse_env_int(
            "OPENCLAW_MAX_STDERR_BYTES", cls._DEFAULT_MAX_STDOUT_BYTES, extra_env=extra_env
        )
        # The total-timeout guard follows the configured OPENCLAW_TIMEOUT so
        # that raising the per-call timeout also extends the hard kill guard.
        # _OPENCLAW_TIMEOUT_SEC acts as a floor so the guard is never lower
        # than the compiled-in default.
        configured_timeout = _parse_env_int(
            "OPENCLAW_TIMEOUT", cls._OPENCLAW_TIMEOUT_SEC, extra_env=extra_env
        )
        total_timeout_sec = max(configured_timeout, cls._OPENCLAW_TIMEOUT_SEC)
        no_output_timeout_sec = _parse_env_int(
            "OPENCLAW_NO_OUTPUT_TIMEOUT", cls._OPENCLAW_NO_OUTPUT_SEC, extra_env=extra_env
        )

        try:
            run_env = {**os.environ, **(extra_env or {})}
            if extra_env and (
                extra_env.get("OPENCLAW_STATE_DIR")
                or extra_env.get("OPENCLAW_CONFIG_PATH")
            ):
                for inherited_key in ("OPENCLAW_HOME", "OPENCLAW_CONFIG"):
                    if inherited_key not in extra_env:
                        run_env.pop(inherited_key, None)
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "env": run_env,
            }
            started_new_session = (
                os.name == "posix" and subprocess.Popen is _STDLIB_POPEN
            )
            if started_new_session:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception as e:
            return 1, "", str(e)

        # Capture the owned POSIX process group immediately before proc can
        # exit, so timeout/cap guards can still signal lingering descendants
        # even if the leader exits early.
        owned_pgid: int | None = None
        if os.name == "posix":
            caller_pgid = os.getpgrp()
            if started_new_session:
                if proc.pid > 0 and proc.pid != caller_pgid:
                    owned_pgid = proc.pid
            else:
                try:
                    candidate_pgid = os.getpgid(proc.pid)
                    if (
                        candidate_pgid > 0
                        and candidate_pgid == proc.pid
                        and candidate_pgid != caller_pgid
                    ):
                        owned_pgid = candidate_pgid
                except (ProcessLookupError, PermissionError, OSError):
                    pass

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        last_log_time = time.monotonic()
        last_output_time = time.monotonic()
        stream_error = ""
        total_stdout_bytes = 0
        total_stderr_bytes = 0
        selector = None
        try:
            # select(2) cannot represent high-numbered pipes on busy workers.
            selector = selectors.DefaultSelector()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    selector.register(stream, selectors.EVENT_READ)
            start = time.monotonic()
            while True:
                elapsed = time.monotonic() - start

                if cancelled is not None and cancelled.is_set():
                    _kill_process_tree(proc, pgid=owned_pgid)
                    break

                # Guard 1: total timeout.
                if elapsed >= total_timeout_sec:
                    stream_error = f"{_LOG_PREFIX}: total timeout after {total_timeout_sec}s"
                    _kill_process_tree(proc, pgid=owned_pgid)
                    _log.warning(
                        "%s: subprocess timeout after %ds (limit %ds), killing process",
                        _LOG_PREFIX, int(elapsed), total_timeout_sec,
                    )
                    break

                # Guard 2: stdout cap (infinite generation).
                if total_stdout_bytes > max_stdout_bytes:
                    stream_error = f"{_LOG_PREFIX}: stdout exceeded {max_stdout_bytes}B"
                    _kill_process_tree(proc, pgid=owned_pgid)
                    _log.warning(
                        "%s: stdout exceeded %dB after %ds, "
                        "killing process (likely infinite generation)",
                        _LOG_PREFIX, max_stdout_bytes, int(elapsed),
                    )
                    break

                # Guard 2b: stderr cap (runaway error/debug loop).
                if total_stderr_bytes > max_stderr_bytes:
                    stream_error = f"{_LOG_PREFIX}: stderr exceeded {max_stderr_bytes}B"
                    _kill_process_tree(proc, pgid=owned_pgid)
                    _log.warning(
                        "%s: stderr exceeded %dB after %ds, "
                        "killing process (runaway stderr)",
                        _LOG_PREFIX, max_stderr_bytes, int(elapsed),
                    )
                    break

                # Guard 3: no-output timeout (API hang).
                if (
                    total_stdout_bytes == 0
                    and (time.monotonic() - last_output_time)
                    >= no_output_timeout_sec
                ):
                    _kill_process_tree(proc, pgid=owned_pgid)
                    # The caller decides whether to retry from the returned stderr, so a log
            # line cannot substitute for the failure reason.
                    stderr_chunks.append(
                        f"\n{_LOG_PREFIX}: no stdout for {no_output_timeout_sec}s "
                        "(likely API hang)\n".encode("utf-8")
                    )
                    _log.warning(
                        "%s: no stdout for %ds after %ds elapsed, "
                        "killing process (likely API hang)",
                        _LOG_PREFIX,
                        no_output_timeout_sec,
                        int(elapsed),
                    )
                    break

                for key, _ in selector.select(timeout=0.5):
                    stream = key.fileobj
                    # Read only available bytes, including after the direct
                    # child exits: descendants may still hold either pipe open.
                    chunk = os.read(stream.fileno(), 8192)
                    if not chunk:
                        selector.unregister(stream)
                        continue
                    if stream is proc.stdout:
                        stdout_chunks.append(chunk)
                        total_stdout_bytes += len(chunk)
                        last_output_time = time.monotonic()
                    else:
                        stderr_chunks.append(chunk)
                        total_stderr_bytes += len(chunk)

                # Keep proc unreaped while descendants still hold stdout/stderr
                # open so proc.pid (and owned_pgid) cannot be recycled before
                # any guard calls _kill_process_tree.
                if not selector.get_map() and proc.poll() is not None:
                    break

                now = time.monotonic()
                if now - last_log_time >= cls._HEARTBEAT_INTERVAL_SEC:
                    _log.debug(
                        "%s: heartbeat: %ds elapsed, stdout=%dB, stderr=%dB",
                        _LOG_PREFIX, int(elapsed),
                        total_stdout_bytes, total_stderr_bytes,
                    )
                    last_log_time = now

        except Exception as exc:
            # The wrapper may already have exited zero while the pipes
            # were being drained. Its status cannot certify a partial read.
            stream_error = f"{_LOG_PREFIX}: output collection failed ({type(exc).__name__})"
            _log.warning(
                "%s: error during streaming", _LOG_PREFIX, exc_info=True,
            )
            _kill_process_tree(proc, pgid=owned_pgid)
        finally:
            if selector is not None:
                selector.close()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        # Reap the direct child after a stream failure as on normal EOF.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc, pgid=owned_pgid)
            _log.warning(
                "%s: process killed after wait timeout", _LOG_PREFIX,
            )

        returncode = proc.returncode if proc.returncode is not None else -1
        stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        if stream_error:
            # A wrapper can exit successfully before a descendant trips
            # the guard. Never route a partial reply as a successful turn.
            if returncode == 0:
                returncode = -1
            stderr_text += f"\n{stream_error}\n"
        return returncode, stdout_text, stderr_text

    # ==================================================================
    # Result builder
    # ==================================================================

    def _build_result(
        self,
        returncode: int,
        stdout: str,
        stderr: str,
        parsed: dict[str, Any] | None,
        container_id: str,
        iteration: int,
        executions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "mode": "hybrid-docker",
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "parsed_json": parsed,
            "container_id": container_id,
            "harbor_image": self._harbor_image,
            "iterations": iteration,
            "harbor_executions": executions,
        }

    # ==================================================================
    # Container detection and setup
    # ==================================================================

    def _docker_inspect_timeout(self) -> int:
        return _parse_env_int(
            "DOCKER_INSPECT_TIMEOUT",
            self._DEFAULT_DOCKER_INSPECT_TIMEOUT,
            extra_env=self._extra_env,
        )

    @staticmethod
    async def _cleanup_docker_subprocess(
        proc: Any, *, owned_pgid: int | None = None, grace_sec: float = 0.5
    ) -> None:
        """Terminate/kill and reap a timed-out or cancelled Docker subprocess."""
        valid_pgid = (
            owned_pgid
            if (
                os.name == "posix"
                and owned_pgid is not None
                and owned_pgid > 0
                and owned_pgid != os.getpgrp()
            )
            else None
        )

        def _signal_proc(method: str, posix_sig_name: str) -> None:
            if valid_pgid is not None:
                try:
                    os.killpg(valid_pgid, getattr(signal, posix_sig_name))
                except OSError:
                    pass
            fn = getattr(proc, method, None)
            if callable(fn):
                try:
                    fn()
                except OSError:
                    pass

        cancelled: asyncio.CancelledError | None = None
        wait = getattr(proc, "wait", None)
        wait_task: asyncio.Future[Any] | None = (
            asyncio.ensure_future(wait()) if callable(wait) else None
        )
        try:
            if getattr(proc, "returncode", None) is None:
                _signal_proc("terminate", "SIGTERM")
                if wait_task is not None and not wait_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(wait_task), timeout=grace_sec)
                    except asyncio.CancelledError as exc:
                        cancelled = exc
                    except TimeoutError:
                        pass

            still_running = getattr(proc, "returncode", None) is None
            group_alive = False
            if valid_pgid is not None:
                try:
                    os.killpg(valid_pgid, 0)
                    group_alive = True
                except ProcessLookupError:
                    group_alive = False
                except OSError:
                    group_alive = still_running

            if still_running or group_alive:
                _signal_proc("kill", "SIGKILL")

            if wait_task is not None and not wait_task.done():
                deadline = time.monotonic() + 5.0
                while not wait_task.done():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(asyncio.shield(wait_task), timeout=remaining)
                    except asyncio.CancelledError as exc:
                        cancelled = exc
                    except TimeoutError:
                        break
        finally:
            if wait_task is not None:
                if not wait_task.done():
                    wait_task.cancel()
                try:
                    await wait_task
                except asyncio.CancelledError as exc:
                    if not wait_task.cancelled():
                        cancelled = exc
                except BaseException:
                    pass
            transport = getattr(proc, "_transport", None)
            if transport is not None and not transport.is_closing():
                transport.close()
        if cancelled is not None:
            raise cancelled

    async def _run_docker_subprocess(
        self,
        *args: str,
        stdout_pipe: bool = True,
        stderr_pipe: bool = True,
        timeout: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Run a host ``docker`` CLI subprocess with bounded timeout and cleanup."""
        effective_timeout = self._docker_inspect_timeout() if timeout is None else timeout
        exec_kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE if stdout_pipe else asyncio.subprocess.DEVNULL,
            "stderr": asyncio.subprocess.PIPE if stderr_pipe else asyncio.subprocess.DEVNULL,
        }
        started_new_session = (
            os.name == "posix"
            and asyncio.create_subprocess_exec is _STDLIB_CREATE_SUBPROCESS_EXEC
        )
        if started_new_session:
            exec_kwargs["start_new_session"] = True

        proc = await asyncio.create_subprocess_exec("docker", *args, **exec_kwargs)

        owned_pgid: int | None = None
        if os.name == "posix":
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0 and pid != os.getpgrp():
                if started_new_session:
                    owned_pgid = pid
                else:
                    try:
                        if os.getpgid(pid) == pid:
                            owned_pgid = pid
                    except OSError:
                        pass

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=effective_timeout,
            )
        except asyncio.TimeoutError as exc:
            await self._cleanup_docker_subprocess(proc, owned_pgid=owned_pgid)
            label = f"docker {args[0]}" if args else "docker"
            raise TimeoutError(f"{label} timed out after {effective_timeout}s") from exc
        except BaseException:
            await self._cleanup_docker_subprocess(proc, owned_pgid=owned_pgid)
            raise

        return proc.returncode if proc.returncode is not None else -1, stdout or b"", stderr or b""

    async def _detect_harbor_container(
        self, environment: BaseEnvironment,
    ) -> str | None:
        """Discover the Harbor Docker container.

        Tries two strategies:

        1. Require one main container for an explicit ``session_id``.
        2. Without a session, use the full Harbor trial name when
           available. A task-only match must identify a single main
           container, regardless of Docker's listing order.
        """
        try:
            raw_session = getattr(environment, "session_id", None)
            session_id = (
                raw_session.strip()
                if isinstance(raw_session, str) and raw_session.strip()
                else ""
            )

            returncode, stdout, _ = await self._run_docker_subprocess(
                "ps", "--format", "{{.ID}} {{.Names}}",
            )
            # Partial output cannot establish that a match is unique.
            if returncode != 0:
                self.logger.warning("%s: docker ps exited with %s", _LOG_PREFIX, returncode)
                return None
            rows = [
                parts
                for line in stdout.decode(errors="replace").splitlines()
                if len(parts := line.strip().split(None, 1)) == 2
            ]

            if session_id:
                # Harbor passes a normalized project name to Docker Compose.
                # Prefer that exact project over legacy token matches.
                project = _compose_project(session_id)
                main = re.compile(rf"{re.escape(project)}(?:-main-|_main_)[0-9]+")
                exact = [cid for cid, name in rows if main.fullmatch(name.lstrip("/"))]
                if exact:
                    return exact[0] if len(exact) == 1 else None

                matches = [
                    cid for cid, name in rows if _container_matches_session(name, session_id)
                ]
                return matches[0] if len(matches) == 1 else None

            # setup() strips the trial suffix for skill lookup. Keep it
            # here so parallel trials do not share image/workdir metadata.
            env_name = getattr(environment, "environment_name", "")
            trial = env_name if isinstance(env_name, str) and "__" in env_name else ""
            source = trial or self._task_name
            if not source.strip():
                return None
            names = {source.lower(), _compose_project(source)}
            prefixes = tuple(f"{name}__" for name in names)
            candidates = []
            for candidate_id, cname in rows:
                main = re.fullmatch(r"(.+)(?:-main-|_main_)[0-9]+", cname.lstrip("/"))
                if not main or "__" not in main.group(1):
                    continue
                project = main.group(1).lower()
                if trial:
                    if project not in names:
                        continue
                elif not project.startswith(prefixes):
                    continue
                candidates.append(candidate_id)
            if len(candidates) != 1:
                return None
            returncode, _, _ = await self._run_docker_subprocess(
                "inspect", candidates[0], stdout_pipe=False, stderr_pipe=False,
            )
            if returncode == 0:
                return candidates[0]
        except TimeoutError as exc:
            _log.warning(
                "%s: timed out detecting Harbor container: %s",
                _LOG_PREFIX, exc,
            )
        except Exception:
            _log.warning(
                "%s: failed to detect Harbor container",
                _LOG_PREFIX, exc_info=True,
            )
        return None

    async def _validate_docker_container(self, container_id: str) -> None:
        timeout = self._docker_inspect_timeout()
        try:
            returncode, _, stderr = await self._run_docker_subprocess(
                "inspect", container_id, timeout=timeout,
            )
        except TimeoutError as exc:
            raise RuntimeError(
                f"Timed out validating Docker container {container_id} "
                f"after {timeout}s"
            ) from exc
        if returncode != 0:
            raise RuntimeError(
                f"Cannot access Docker container {container_id}\n"
                f"stderr={stderr.decode(errors='replace')}"
            )

    async def _setup_container_info(self, container_id: str) -> None:
        # Image name.
        try:
            returncode, stdout, _ = await self._run_docker_subprocess(
                "inspect", "--format", "{{.Config.Image}}", container_id,
            )
            self._harbor_image = (
                stdout.decode(errors="replace").strip()
                if returncode == 0
                else None
            )
        except TimeoutError as exc:
            _log.warning(
                "%s: timed out inspecting image for container %s: %s",
                _LOG_PREFIX, container_id, exc,
            )
            self._harbor_image = None

        # Working directory.
        try:
            returncode, stdout, _ = await self._run_docker_subprocess(
                "inspect", "--format", "{{.Config.WorkingDir}}", container_id,
            )
            self._harbor_workdir = (
                stdout.decode(errors="replace").strip()
                if returncode == 0
                else "/app"
            )
        except TimeoutError as exc:
            _log.warning(
                "%s: timed out inspecting working directory for container %s: %s",
                _LOG_PREFIX, container_id, exc,
            )
            self._harbor_workdir = "/app"
        if not self._harbor_workdir:
            self._harbor_workdir = "/app"

        self._harbor_container_id = container_id

    # ==================================================================
    # Command execution in container
    # ==================================================================

    async def _env_exec(
        self, environment: BaseEnvironment, command: str,
    ) -> Any:
        """Execute *command* inside the Docker container with a safety timeout.

        Uses ``asyncio.wait_for`` to prevent infinite hangs.  Timeout is
        configurable via ``DOCKER_EXEC_TIMEOUT`` env var (default 600 s).
        """
        timeout = _parse_env_int(
            "DOCKER_EXEC_TIMEOUT", self._DEFAULT_DOCKER_EXEC_TIMEOUT, extra_env=self._extra_env
        )
        start = time.monotonic()

        try:
            result = await asyncio.wait_for(
                environment.exec(command),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            self.logger.warning(
                "%s: docker exec stuck for %ds, returning timeout result: %s",
                _LOG_PREFIX, timeout, command[:100],
            )
            return self._make_timeout_result(command, timeout)

        elapsed = time.monotonic() - start
        if elapsed > self._SLOW_EXEC_THRESHOLD_SEC:
            self.logger.info(
                "%s: slow docker exec (%ds): %s",
                _LOG_PREFIX, int(elapsed), command[:100],
            )
        return result

    @staticmethod
    def _make_timeout_result(command: str, timeout: int) -> Any:
        """Return a synthetic result object for timed-out commands."""

        class _TimeoutResult:
            exit_code: int = -1
            stdout: str = f"ERROR: command timed out after {timeout}s"
            stderr: str = ""
            returncode: int = -1

        return _TimeoutResult()

    @staticmethod
    def _result_stdout(result: Any) -> str:
        return getattr(result, "stdout", "") or ""

    @staticmethod
    def _result_stderr(result: Any) -> str:
        return getattr(result, "stderr", "") or ""

    @staticmethod
    def _result_exit_code(result: Any) -> int:
        for field in ("return_code", "exit_code", "returncode"):
            value = getattr(result, field, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, str):
                try:
                    return int(value)
                except ValueError:
                    continue
        # Match the adapter's timeout result when no status is available.
        return -1

    # ==================================================================
    # OpenClaw output parsing
    # ==================================================================

    @staticmethod
    def _extract_toolcall_commands(parsed: dict[str, Any]) -> list[str]:
        """Extract exec commands from OpenClaw toolCall responses."""
        commands: list[str] = []

        # One reply may mirror a call in both payloads and metadata.
        # Identical commands with different IDs are separate executions.
        seen: set[tuple[str, str]] = set()

        def collect(entry: Any) -> None:
            command = _command_from_tool_entry(entry)
            if not command:
                return
            call_id = entry.get("id")
            if isinstance(call_id, str) and call_id.strip():
                # Preserve the existing comparison for padded mirrors without
                # changing the command that reaches Harbor.
                key = (call_id, command.strip())
                if key in seen:
                    return
                seen.add(key)
            commands.append(command)

        # Check payloads for toolCall entries.
        payloads = parsed.get("payloads")
        if not isinstance(payloads, list):
            payloads = []
        for item in payloads:
            if not isinstance(item, dict):
                continue
            content = item.get("content", [])
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") in ("toolCall", "function"):
                        collect(c)

        # Also check meta-level toolCalls.
        meta = _dict_or_empty(parsed.get("meta"))
        for key in ("toolCalls", "tool_calls"):
            calls = meta.get(key, [])
            if isinstance(calls, list):
                for call in calls:
                    collect(call)
        return commands

    @staticmethod
    def _extract_commands_from_text(text: str) -> list[str]:
        commands: list[str] = []
        for segment in _split_markdown_segments(text):
            if (
                segment.is_fenced
                and segment.closed
                and segment.language in _SHELL_FENCE_LANGS
                and segment.content.strip()
            ):
                commands.append(segment.content)
        return commands

    @classmethod
    def _select_reply(cls, stdout: str, stderr: str) -> tuple[dict[str, Any] | None, str]:
        """Select one envelope and its source without retaining the diagnostic log."""
        best = None
        source = ""
        best_rank = -1
        for stream, text in (("STDOUT", stdout), ("STDERR", stderr)):
            if not text:
                continue
            for data in cls._iter_json_dicts(text):
                if "payloads" not in data and "meta" not in data:
                    rank = 1 if data else 0
                elif _turn_failed(data) or _has_reply_fields(_routing_reply(data)):
                    # Check failures on the original envelope before routing drops metadata.
                    return data, stream
                elif "payloads" in data and _has_reply_fields(data):
                    # Only filtered payloads can hide a warning that rules out a retry.
                    rank = 5
                elif "agentMeta" in _dict_or_empty(data.get("meta")):
                    # A startup log may carry agentMeta before OpenClaw
                    # reports the session needed to resume a timed-out turn.
                    rank = 4 if _reply_session_id(data) else 3
                else:
                    rank = 2

                # The first record of a given priority wins across both streams.
                if rank > best_rank:
                    best, source, best_rank = data, stream, rank
        return best, source

    @staticmethod
    def _skip_invalid_record(text: str, start: int, unclosed: set[int]) -> int:
        """Find the end of a log value without decoding it or recursing."""
        depth = 0
        # Recovery restarts by line. Track the outermost open container of
        # each later line, even when it follows a balanced prefix like [info].
        openers: dict[int, int] = {}
        track = False
        quoted = False
        pos = start
        while pos < len(text):
            char = text[pos]
            pos += 1
            if char == "\n":
                track = True
            if quoted and char == "\\":
                pos += 1  # Escaped quote or backslash.
            elif char == '"':
                quoted = not quoted
            elif not quoted:
                if char in "[{":
                    if pos - 1 in unclosed:
                        break
                    depth += 1
                    if track:
                        openers[depth] = pos - 1
                        track = False
                elif char in "]}":
                    if openers.pop(depth, None) is not None:
                        track = True
                    depth -= 1
                    if depth == 0:
                        return pos
        # Each remaining opener would scan to EOF again on its own.
        unclosed.update(openers.values())
        # A truncated log may precede a valid reply on the next line.
        newline = text.find("\n", start)
        return len(text) if newline == -1 else newline + 1

    @staticmethod
    def _iter_json_dicts(text: str) -> Iterator[dict[str, Any]]:
        """Yield top-level JSON objects in stream order after stripping ANSI codes."""
        cleaned = OpenClawExternalAgent._strip_ansi(text).strip()
        if not cleaned:
            return

        decoder = json.JSONDecoder(strict=False, object_pairs_hook=_reply_object)
        unclosed: set[int] = set()
        pos = 0
        while match := _JSON_CONTAINER_RE.search(cleaned, pos):
            start = match.start()
            try:
                # Consume a complete array as one log value. Its entries
                # can contain previous turns that look like fresh replies.
                parsed, end = decoder.raw_decode(cleaned, start)
            except (ValueError, RecursionError) as exc:
                # Keep scanning after a non-JSON prefix such as [info].
                # Once decoding has begun, a syntax error (e.g. a trailing
                # comma) must not turn nested history into a fresh reply.
                if isinstance(exc, json.JSONDecodeError) and exc.pos == start + 1:
                    pos = start + 1
                else:
                    pos = OpenClawExternalAgent._skip_invalid_record(cleaned, start, unclosed)
                continue
            if isinstance(parsed, dict):
                yield parsed
            pos = end

    @classmethod
    def _parse_openclaw_response(
        cls, stdout_text: str, stderr_text: str
    ) -> dict[str, Any] | None:
        """Select the OpenClaw agent reply across stdout and stderr.

        Structured JSON log lines (e.g. ``{"level":"warn",...}``) on either
        stream must not shadow a real agent envelope carrying ``payloads`` or
        ``meta``.
        """
        return cls._select_reply(stdout_text, stderr_text)[0]

    @classmethod
    def _try_parse_json(cls, text: str) -> dict[str, Any] | None:
        """Attempt to parse *text* as JSON, preferring OpenClaw reply envelopes."""
        return cls._select_reply(text, "")[0]

    @staticmethod
    def _extract_final_text(
        data: dict[str, Any], *, for_commands: bool = False
    ) -> str | None:
        """Extract the final visible/raw text from OpenClaw response dict."""
        if not data:
            return None

        def nonblank(value: Any) -> str | None:
            # The opening fence can start on the very first line.
            if isinstance(value, str) and value.strip():
                return value if for_commands else value.strip()
            return None

        meta = _dict_or_empty(data.get("meta"))
        visible = nonblank(meta.get("finalAssistantVisibleText"))
        if visible:
            return visible

        payloads = data.get("payloads")
        if isinstance(payloads, list):
            texts: list[str] = []

            def append_block(value: str) -> None:
                if for_commands:
                    # Joining supplies one line break. Extra breaks and
                    # whitespace-only rows can be literal heredoc data.
                    texts.append(re.sub(r"\A\r?\n|\r?\n\Z", "", value))
                elif value.strip():
                    texts.append(value.strip("\r\n"))

            for item in payloads:
                if isinstance(item, dict):
                    text = item.get("text")
                    content = item.get("content")
                    if isinstance(text, str) and (text.strip() or not content):
                        append_block(text)
                        continue
                    # Some replies carry only structured content. Read
                    # visible text once, excluding reasoning and tool data.
                    if isinstance(content, list):
                        for block in content:
                            if (
                                not isinstance(block, dict)
                                or block.get("type") != "text"
                            ):
                                continue
                            value = block.get("text")
                            if isinstance(value, str):
                                append_block(value)
            text = nonblank("\n".join(texts))
            if text:
                return text

        # Raw drafts can still mention a command or completion marker that
        # the agent left out of the visible reply.
        return nonblank(meta.get("finalAssistantRawText"))

    @staticmethod
    def _strip_ansi(text: str) -> str:
        return re.sub(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])", "", text)

    # ==================================================================
    # Context population
    # ==================================================================

    def _populate_context(
        self, context: AgentContext, execution: dict[str, Any],
    ) -> None:
        metadata: dict[str, Any] = {
            "openclaw_execution_mode": execution.get("mode"),
            "harbor_executions": execution.get("harbor_executions", []),
            "iterations": execution.get("iterations", 0),
            "openclaw_profile_dir": execution.get("openclaw_profile_dir"),
            "stdout": execution.get("stdout", ""),
            "stderr": execution.get("stderr", ""),
            "exit_code": execution.get("returncode"),
        }

        # Include per-round token usage from session JSONL.
        session_tokens = execution.get("session_tokens")
        if session_tokens:
            metadata["session_tokens"] = session_tokens

        parsed = execution.get("parsed_json")
        if isinstance(parsed, dict):
            meta = _dict_or_empty(parsed.get("meta"))
            agent_meta = _dict_or_empty(meta.get("agentMeta"))
            prompt_report = _dict_or_empty(meta.get("systemPromptReport"))

            metadata["openclaw"] = {
                "provider": agent_meta.get("provider"),
                "model": agent_meta.get("model"),
                "session_id": _session_id(agent_meta),
                "stop_reason": _failed_stop_reason(parsed) or meta.get("stopReason"),
                "workspace_dir": prompt_report.get("workspaceDir"),
            }

            # Successful turns must report the same text used for routing.
            # Keep failure diagnostics and the original streams intact.
            message = _routing_reply(parsed) if execution.get("returncode") == 0 else parsed
            final_message = self._extract_final_text(message)
            if final_message:
                metadata["final_message"] = final_message

        self._safe_setattr(context, "metadata", metadata)

    @staticmethod
    def _safe_setattr(obj: Any, name: str, value: Any) -> None:
        """Set attribute *name* on *obj*, logging a warning on failure."""
        try:
            setattr(obj, name, value)
        except Exception:
            _log.warning(
                "%s: failed to set %s on context object",
                _LOG_PREFIX, name, exc_info=True,
            )
