#!/usr/bin/env python3
"""Enforce Skill Ledger exposure decisions for managed Qwen Code skills.

The hook is intentionally fail-open. It protects model-triggered ``skill``
tool calls for managed project and user Qwen skills, while unsupported,
unmanaged, ambiguous, or inaccessible sources continue without a Qwen
permission override.
"""

import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hook_config import env_flag_enabled, env_hook_policy, normalize_hook_policy
from trace_context import trace_context, with_trace_context

_TOOL_NAME = "skill"
_CHECK_TIMEOUT_SECONDS = 5
_INIT_TIMEOUT_SECONDS = 3
_DEFAULT_POLICY = "ask"
_HOOK_ENABLED = env_flag_enabled("SKILL_LEDGER_HOOK_ENABLED", True)
_LEDGER_STATUSES = frozenset({"pass", "none", "drifted", "warn", "deny", "tampered"})
_MAX_FRONTMATTER_LINES = 128
_ENV_VAR_PATTERN = re.compile(r"\$(?:(\w+)|{([^}]+)})", flags=re.ASCII)
_YAML_COMMENT_SUFFIX_RE = re.compile(r"[ \t]+#.*")
_YAML_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")
_YAML_MAPPING_SEP_RE = re.compile(r":(?:[ \t]|$)")
_YAML_BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]?\d*|\d*[+-]?)(?:[ \t]+#.*)?$")
_YAML_DOUBLE_QUOTED_ESCAPES: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}


@dataclass(frozen=True)
class _ResolvedSkill:
    """One safely resolved disk Skill and its model-visibility metadata."""

    directory: Path
    disable_model_invocation: bool


def _noop() -> str:
    """Return an empty Qwen HookOutput without overriding host permissions."""
    return json.dumps({})


def _system_message(reason: str) -> str:
    """Return a visible warning without approving the tool call."""
    return json.dumps({"systemMessage": reason}, ensure_ascii=False)


def _permission_decision(decision: str, reason: str) -> str:
    """Return an official Qwen PreToolUse permission decision."""
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        },
        ensure_ascii=False,
    )


def _diagnostic(
    code: str,
    input_data: dict[str, Any],
    *,
    skill_name: str | None = None,
    status: str | None = None,
    detail: str | None = None,
) -> None:
    """Write one structured, session-correlated diagnostic to stderr."""
    payload: dict[str, str] = {
        "event": "skill_ledger_hook",
        "code": code,
        **trace_context(input_data),
    }
    if skill_name:
        payload["skill_name"] = skill_name
    if status:
        payload["status"] = status
    if detail:
        payload["detail"] = detail
    print(
        "qwen-skill-ledger-hook: "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        file=sys.stderr,
    )


def _read_policy(input_data: dict[str, Any]) -> str:
    """Return the configured Skill Ledger mode, defaulting invalid values to ask."""
    raw = os.environ.get("SKILL_LEDGER_MODE")
    policy = env_hook_policy("SKILL_LEDGER_MODE", _DEFAULT_POLICY)
    if "SKILL_LEDGER_MODE" in os.environ and normalize_hook_policy(raw, "") == "":
        _diagnostic(
            "invalid_policy", input_data, detail="invalid SKILL_LEDGER_MODE; using ask"
        )
    return policy


def _valid_skill_name(skill_name: str) -> bool:
    """Reject path-like values without using them for filesystem lookup."""
    return bool(
        skill_name
        and skill_name not in {".", ".."}
        and "/" not in skill_name
        and "\\" not in skill_name
        and "\x00" not in skill_name
        and not Path(skill_name).is_absolute()
    )


def _decode_double_quoted_line(
    segment: str,
) -> tuple[bool, bool, str | None, str]:
    """Decode one physical line inside a YAML double-quoted scalar."""
    chars: list[str] = []
    last_unescaped_ws_start: int | None = None
    pos = 0
    length = len(segment)
    while pos < length:
        ch = segment[pos]
        if ch == '"':
            return True, False, "".join(chars), segment[pos + 1 :]
        if ch == "\\":
            last_unescaped_ws_start = None
            if pos + 1 >= length:
                return False, True, "".join(chars), ""
            esc = segment[pos + 1]
            if esc in _YAML_DOUBLE_QUOTED_ESCAPES:
                chars.append(_YAML_DOUBLE_QUOTED_ESCAPES[esc])
                pos += 2
                continue
            if esc in {"x", "u", "U"}:
                width = {"x": 2, "u": 4, "U": 8}[esc]
                hex_part = segment[pos + 2 : pos + 2 + width]
                if len(hex_part) != width:
                    return True, False, None, ""
                try:
                    codepoint = int(hex_part, 16)
                except ValueError:
                    return True, False, None, ""
                if 0xD800 <= codepoint <= 0xDFFF or codepoint > 0x10FFFF:
                    return True, False, None, ""
                chars.append(chr(codepoint))
                pos += 2 + width
                continue
            return True, False, None, ""
        if ch in {" ", "\t"}:
            if last_unescaped_ws_start is None:
                last_unescaped_ws_start = len(chars)
        else:
            last_unescaped_ws_start = None
        chars.append(ch)
        pos += 1
    if last_unescaped_ws_start is not None:
        del chars[last_unescaped_ws_start:]
    return False, False, "".join(chars), ""


def _decode_single_quoted_line(segment: str) -> tuple[bool, str, str]:
    """Decode one physical line inside a YAML single-quoted scalar."""
    chars: list[str] = []
    pos = 0
    length = len(segment)
    while pos < length:
        if segment[pos] == "'":
            if pos + 1 < length and segment[pos + 1] == "'":
                chars.append("'")
                pos += 2
                continue
            return True, "".join(chars), segment[pos + 1 :]
        chars.append(segment[pos])
        pos += 1
    return False, "".join(chars).rstrip(" \t"), ""


def _scan_quoted_scalar(
    first_raw: str,
    lines: list[str],
    next_index: int,
) -> tuple[str | None, str, int]:
    """Scan a single- or multiline YAML quoted scalar and return ``(text, suffix, next_index)``."""
    quote = first_raw[0]
    segment = first_raw[1:]
    idx = next_index
    chunks: list[str] = []
    while True:
        if quote == '"':
            closed, escaped_eol, text, suffix = _decode_double_quoted_line(segment)
            if text is None:
                return None, "", idx
        else:
            closed, text, suffix = _decode_single_quoted_line(segment)
            escaped_eol = False
        chunks.append(text)
        if closed:
            return "".join(chunks), suffix, idx
        if idx >= len(lines):
            return None, "", idx
        blank_lines = 0
        while idx < len(lines) and not lines[idx].strip():
            blank_lines += 1
            idx += 1
        if idx >= len(lines):
            return None, "", idx
        if not escaped_eol:
            chunks.append("\n" * blank_lines if blank_lines else " ")
        elif blank_lines:
            chunks.append("\n" * blank_lines)
        segment = lines[idx].lstrip(" \t")
        idx += 1


def _consume_quoted_scalar(
    first_raw: str,
    lines: list[str],
    next_index: int,
) -> tuple[str | None, int]:
    """Decode a single- or multiline YAML quoted scalar starting at *first_raw*."""
    decoded, suffix, idx = _scan_quoted_scalar(first_raw, lines, next_index)
    if decoded is None:
        return None, idx
    if suffix.strip() and not _YAML_COMMENT_SUFFIX_RE.fullmatch(suffix):
        return None, idx
    return decoded, idx


def _split_mapping_entry(text: str) -> tuple[str, str] | None:
    """Split an unquoted YAML mapping line, preferring ``: ``/``:\\t``/EOL."""
    match = _YAML_MAPPING_SEP_RE.search(text)
    if match is not None:
        return (
            text[: match.start()].rstrip(" \t"),
            text[match.start() + 1 :].lstrip(" \t"),
        )
    key, separator, value = text.partition(":")
    if not separator:
        return None
    return key.rstrip(" \t"), value.lstrip(" \t")


def _consume_nested_line(
    stripped: str,
    lines: list[str],
    next_index: int,
    nested_indent: int,
) -> int:
    """Skip a nested YAML line, consuming any valid multiline scalar it opens."""
    rest = stripped
    content_indent = nested_indent
    had_sequence_marker = False
    while rest.startswith("-") and (len(rest) == 1 or rest[1] in {" ", "\t"}):
        had_sequence_marker = True
        after_dash = rest[1:]
        trimmed = after_dash.lstrip(" \t")
        content_indent += 1 + (len(after_dash) - len(trimmed))
        rest = trimmed
    if not rest or rest.startswith("#"):
        return next_index

    if rest.startswith(('"', "'")):
        decoded, suffix, end_idx = _scan_quoted_scalar(rest, lines, next_index)
        if decoded is None:
            return next_index
        remainder = suffix.lstrip(" \t")
        if end_idx == next_index and remainder.startswith(":"):
            raw_value = remainder[1:].lstrip(" \t")
            plain_indent = content_indent
        else:
            if suffix.strip() and not _YAML_COMMENT_SUFFIX_RE.fullmatch(suffix):
                return next_index
            return end_idx
    else:
        match = _YAML_MAPPING_SEP_RE.search(rest)
        if match is None:
            if had_sequence_marker and _YAML_BLOCK_SCALAR_RE.fullmatch(
                rest.rstrip(" \t")
            ):
                _, end_idx = _consume_block_scalar(lines, next_index, nested_indent)
                return end_idx
            if not rest.startswith(("{", "[", "?", "&", "!", "*")):
                continuation_indent = (
                    nested_indent if had_sequence_marker else nested_indent - 1
                )
                _, end_idx = _consume_block_scalar(
                    lines, next_index, continuation_indent
                )
                return end_idx
            return next_index
        raw_value = rest[match.start() + 1 :].lstrip(" \t")
        plain_indent = content_indent

    if raw_value.startswith(('"', "'")):
        decoded, end_idx = _consume_quoted_scalar(raw_value, lines, next_index)
        if decoded is None:
            return next_index
        return end_idx
    if _YAML_BLOCK_SCALAR_RE.fullmatch(raw_value.rstrip(" \t")):
        _, end_idx = _consume_block_scalar(lines, next_index, plain_indent)
        return end_idx
    if raw_value and not raw_value.startswith(("#", "{", "[", "&", "!", "*")):
        _, end_idx = _consume_block_scalar(lines, next_index, plain_indent)
        return end_idx
    return next_index


def _parse_quoted_scalar(raw: str) -> tuple[bool, str | None]:
    """Decode a single-line YAML single- or double-quoted scalar."""
    if raw.startswith(('"', "'")):
        decoded, _ = _consume_quoted_scalar(raw, [], 0)
        return True, decoded
    return False, None


def _strip_unquoted_comment(raw: str) -> str:
    """Remove a YAML inline comment from an unquoted scalar."""
    if raw.startswith("#"):
        return ""
    return _YAML_INLINE_COMMENT_RE.split(raw, maxsplit=1)[0].rstrip(" \t")


def _frontmatter_scalar(value: str) -> str | None:
    """Parse the plain or quoted scalar forms accepted for a Skill name."""
    raw = value.strip()
    if not raw:
        return None
    is_quoted, decoded = _parse_quoted_scalar(raw)
    if is_quoted:
        return decoded.strip() if decoded is not None and decoded.strip() else None
    unquoted = _strip_unquoted_comment(raw)
    return unquoted or None


def _frontmatter_disables_model(value: str) -> bool | None:
    """Parse Qwen's boolean-or-literal-"true" model-invocation flag."""
    raw = value.strip()
    if not raw:
        return False
    is_quoted, decoded = _parse_quoted_scalar(raw)
    if is_quoted:
        if decoded is None:
            return None
        return decoded == "true"
    unquoted = _strip_unquoted_comment(raw)
    return unquoted.lower() == "true"


def _read_frontmatter_lines(skill_file: Path) -> list[str] | None:
    """Read bounded raw lines between column-zero ``---`` delimiters."""
    try:
        with skill_file.open(encoding="utf-8-sig") as stream:
            opening = stream.readline().rstrip("\r\n")
            if opening.rstrip(" \t") != "---":
                return None
            lines: list[str] = []
            for _ in range(_MAX_FRONTMATTER_LINES):
                line = stream.readline()
                if not line:
                    return None
                raw_line = line.rstrip("\r\n")
                if raw_line[:1] not in {" ", "\t"} and raw_line.rstrip(" \t") == "---":
                    return lines
                lines.append(raw_line)
    except (OSError, UnicodeError):
        return None
    return None


def _consume_block_scalar(
    lines: list[str],
    next_index: int,
    root_indent: int,
) -> tuple[bool, int]:
    """Consume an explicit YAML block scalar (``|``/``>``) and report content."""
    has_content = False
    idx = next_index
    total = len(lines)
    while idx < total:
        raw_line = lines[idx]
        if not raw_line.strip():
            idx += 1
            continue
        leading_spaces = len(raw_line) - len(raw_line.lstrip(" "))
        if leading_spaces <= root_indent:
            break
        has_content = True
        idx += 1
    return has_content, idx


def _consume_plain_description_continuation(
    lines: list[str],
    next_index: int,
    root_indent: int,
) -> tuple[bool | None, int]:
    """Consume indented continuation lines after an empty ``description:``."""
    has_content = False
    idx = next_index
    total = len(lines)
    while idx < total:
        raw_line = lines[idx]
        if not raw_line.strip():
            idx += 1
            continue
        leading_ws = len(raw_line) - len(raw_line.lstrip(" \t"))
        stripped = raw_line[leading_ws:]
        if stripped.startswith("#"):
            idx += 1
            continue
        leading_spaces = len(raw_line) - len(raw_line.lstrip(" "))
        if leading_spaces <= root_indent:
            break
        if not has_content and stripped.startswith(('"', "'")):
            decoded, next_idx = _consume_quoted_scalar(stripped, lines, idx + 1)
            if decoded is None:
                return None, next_idx
            return bool(decoded.strip()), next_idx
        unquoted = _strip_unquoted_comment(stripped)
        if unquoted and unquoted.lower() not in {"null", "~"}:
            has_content = True
        idx += 1
    return has_content, idx


def _parse_simple_value(value: str) -> str | bool | None:
    """Mirror Qwen Code yaml-parser.ts parseValue() for simple fallback lines."""
    if value == "true":
        return True
    if value == "false":
        return False
    if value == "null":
        return None
    if value == "":
        return ""
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


def _parse_simple_frontmatter(lines: list[str]) -> tuple[str, bool] | None:
    """Mirror Qwen Code yaml-parser.ts parseSimple() fallback for invalid YAML."""
    filtered = [
        line for line in lines if line.strip() and not line.strip().startswith("#")
    ]
    fields: dict[str, Any] = {}
    current_key = ""
    current_array: list[Any] = []
    in_array = False
    in_object = False
    object_key = ""

    for idx, line in enumerate(filtered):
        if line.startswith("  - "):
            if not in_array:
                in_array = True
                current_array = []
            parsed_item = _parse_simple_value(line[4:].strip())
            if parsed_item is not None:
                current_array.append(parsed_item)
            continue

        if in_array:
            fields[current_key] = current_array
            in_array = False
            current_array = []
            current_key = ""

        if line.startswith("  ") and in_object:
            continue

        if in_object:
            fields[object_key] = {}
            in_object = False
            object_key = ""

        if ":" in line:
            key, value_raw = line.split(":", 1)
            value = value_raw.strip()
            if value == "":
                current_key = key.strip()
                if idx + 1 < len(filtered):
                    next_line = filtered[idx + 1]
                    if next_line.startswith("  - "):
                        continue
                    if next_line.startswith("  "):
                        in_object = True
                        object_key = current_key
                        current_key = ""
                        continue
            else:
                parsed = _parse_simple_value(value)
                if parsed is None:
                    fields.pop(key.strip(), None)
                else:
                    fields[key.strip()] = parsed

    if in_array:
        fields[current_key] = current_array
    if in_object:
        fields[object_key] = {}

    name_raw = fields.get("name")
    description_raw = fields.get("description")
    if name_raw is None or isinstance(name_raw, (dict, list)):
        return None
    name = (
        str(name_raw).lower() if isinstance(name_raw, bool) else str(name_raw)
    ).strip()
    if not name:
        return None
    if description_raw is None:
        return None
    if isinstance(description_raw, str) and not description_raw.strip():
        return None
    if isinstance(description_raw, list) and not description_raw:
        return None

    disable_raw = fields.get("disable-model-invocation")
    disable_model_invocation = disable_raw is True or disable_raw == "true"
    return name, disable_model_invocation


def _skill_frontmatter_metadata(skill_file: Path) -> tuple[str, bool] | None:
    """Read bounded metadata needed to identify one model-visible Skill."""
    lines = _read_frontmatter_lines(skill_file)
    if lines is None:
        return None

    root_indent: int | None = None
    name: str | None = None
    description_present = False
    disable_model_invocation = False
    idx = 0
    total = len(lines)

    while idx < total:
        raw_line = lines[idx]
        if not raw_line.strip():
            idx += 1
            continue
        leading_ws = len(raw_line) - len(raw_line.lstrip(" \t"))
        stripped = raw_line[leading_ws:]
        if stripped.startswith("#"):
            idx += 1
            continue
        if "\t" in raw_line[:leading_ws]:
            return _parse_simple_frontmatter(lines)
        indent = leading_ws
        if root_indent is None:
            root_indent = indent
        elif indent < root_indent:
            return _parse_simple_frontmatter(lines)
        elif indent > root_indent:
            idx = _consume_nested_line(stripped, lines, idx + 1, indent)
            continue

        idx += 1
        mapping_entry = _split_mapping_entry(stripped)
        if mapping_entry is None:
            continue
        key, raw_value = mapping_entry

        if raw_value.startswith(('"', "'")):
            decoded, end_idx = _consume_quoted_scalar(raw_value, lines, idx)
            if decoded is None:
                if key in {"name", "description", "disable-model-invocation"}:
                    return None
                continue
            idx = end_idx
            if key == "name":
                name = decoded.strip() or None
            elif key == "description":
                description_present = bool(decoded.strip())
            elif key == "disable-model-invocation":
                disable_model_invocation = decoded == "true"
            continue

        if _YAML_BLOCK_SCALAR_RE.fullmatch(raw_value.rstrip(" \t")):
            has_content, idx = _consume_block_scalar(lines, idx, root_indent)
            if key == "description":
                description_present = has_content
            continue

        if not raw_value or raw_value.startswith("#"):
            if key == "name":
                name = None
            elif key == "description":
                continued, idx = _consume_plain_description_continuation(
                    lines, idx, root_indent
                )
                if continued is None:
                    return None
                description_present = continued
            elif key == "disable-model-invocation":
                disable_model_invocation = False
            continue

        unquoted = _strip_unquoted_comment(raw_value)
        if key == "name":
            name = unquoted or None
        elif key == "description":
            description_present = bool(unquoted) and unquoted.lower() not in {
                "null",
                "~",
            }
        elif key == "disable-model-invocation":
            disable_model_invocation = unquoted.lower() == "true"
        if not raw_value.startswith(("{", "[", "&", "!", "*")):
            _, idx = _consume_block_scalar(lines, idx, root_indent)

    if name is None or not description_present:
        return None
    return name, disable_model_invocation


def _qwen_home(cwd: str) -> Path:
    """Resolve QWEN_HOME with the path semantics used by Qwen Code."""
    configured = os.environ.get("QWEN_HOME")
    if not configured:
        return Path.home() / ".qwen"

    resolved = configured
    if resolved == "~" or resolved.startswith("~/") or resolved.startswith("~\\"):
        suffix = resolved[2:] if resolved != "~" else ""
        segments = [segment for segment in re.split(r"[/\\]+", suffix) if segment]
        return Path.home().joinpath(*segments)

    configured_path = Path(resolved)
    if not configured_path.is_absolute():
        configured_path = Path(cwd) / configured_path
    return configured_path.resolve(strict=False)


def _supported_skill_bases(cwd: str) -> list[Path]:
    """Return project then user Qwen skill roots in runtime precedence order."""
    return [Path(cwd) / ".qwen" / "skills", _qwen_home(cwd) / "skills"]


def _candidate_skill_dirs(
    base: Path,
    skill_name: str,
    input_data: dict[str, Any],
) -> tuple[list[_ResolvedSkill], bool]:
    """Return matching candidates and whether the root itself was inaccessible."""
    try:
        if not base.exists():
            return [], False
        resolved_base = base.resolve(strict=True)
        if not resolved_base.is_dir():
            _diagnostic(
                "invalid_skill_root",
                input_data,
                skill_name=skill_name,
                detail=str(base),
            )
            return [], True
        entries = sorted(base.iterdir(), key=lambda path: path.name)
    except (OSError, ValueError) as exc:
        _diagnostic(
            "inaccessible_skill_root",
            input_data,
            skill_name=skill_name,
            detail=f"{base}: {type(exc).__name__}",
        )
        return [], True

    matches: list[_ResolvedSkill] = []
    for entry in entries:
        try:
            entry.lstat()
            resolved_dir = entry.resolve(strict=True)
            if not resolved_dir.is_relative_to(resolved_base):
                _diagnostic(
                    "symlink_outside_skill_root",
                    input_data,
                    skill_name=skill_name,
                    detail=str(entry),
                )
                continue
            if not stat.S_ISDIR(resolved_dir.stat().st_mode):
                continue

            skill_file = (resolved_dir / "SKILL.md").resolve(strict=True)
            if not skill_file.is_relative_to(resolved_base):
                _diagnostic(
                    "skill_file_outside_skill_root",
                    input_data,
                    skill_name=skill_name,
                    detail=str(entry),
                )
                continue
            if not stat.S_ISREG(skill_file.stat().st_mode):
                continue
        except (OSError, RuntimeError, ValueError) as exc:
            _diagnostic(
                "invalid_skill_candidate",
                input_data,
                skill_name=skill_name,
                detail=f"{entry}: {type(exc).__name__}",
            )
            continue

        metadata = _skill_frontmatter_metadata(skill_file)
        if metadata is not None and metadata[0] == skill_name:
            matches.append(
                _ResolvedSkill(
                    directory=resolved_dir,
                    disable_model_invocation=metadata[1],
                )
            )
    return matches, False


def _resolve_skill_dir(
    skill_name: str,
    cwd: str,
    input_data: dict[str, Any],
) -> _ResolvedSkill | None:
    """Resolve one supported Qwen skill without guessing ambiguous sources."""
    if not _valid_skill_name(skill_name):
        _diagnostic("invalid_skill_name", input_data, skill_name=skill_name)
        return None

    try:
        skill_bases = _supported_skill_bases(cwd)
    except (OSError, RuntimeError, ValueError) as exc:
        _diagnostic(
            "invalid_qwen_home",
            input_data,
            skill_name=skill_name,
            detail=type(exc).__name__,
        )
        return None

    for base in skill_bases:
        candidates, root_failed = _candidate_skill_dirs(base, skill_name, input_data)
        if root_failed:
            return None
        if len(candidates) > 1:
            _diagnostic(
                "ambiguous_same_level",
                input_data,
                skill_name=skill_name,
                detail=str(base),
            )
            return None
        if candidates:
            return candidates[0]

    _diagnostic(
        "unsupported_or_unresolved",
        input_data,
        skill_name=skill_name,
    )
    return None


def _strip_json_comments(content: str) -> str:
    """Remove JSON comments without treating comment markers in strings as syntax."""
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(content):
        char = content[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        next_char = content[index + 1] if index + 1 < len(content) else ""
        if char == "/" and next_char == "/":
            output.extend((" ", " "))
            index += 2
            while index < len(content) and content[index] not in "\r\n":
                output.append(" ")
                index += 1
            continue
        if char == "/" and next_char == "*":
            output.extend((" ", " "))
            index += 2
            while index < len(content):
                if (
                    content[index] == "*"
                    and index + 1 < len(content)
                    and content[index + 1] == "/"
                ):
                    output.extend((" ", " "))
                    index += 2
                    break
                output.append(content[index] if content[index] in "\r\n" else " ")
                index += 1
            else:
                raise ValueError("unterminated block comment")
            continue

        output.append(char)
        index += 1
    return "".join(output)


def _resolve_settings_path(value: str, cwd: str) -> Path:
    """Resolve a Qwen system settings override against the hook working dir."""
    path = Path(value)
    return path if path.is_absolute() else (Path(cwd) / path).resolve(strict=False)


def _system_settings_path(cwd: str) -> Path:
    """Return Qwen's platform-specific system settings path."""
    configured = os.environ.get("QWEN_CODE_SYSTEM_SETTINGS_PATH")
    if configured:
        return _resolve_settings_path(configured, cwd)
    if sys.platform == "darwin":
        return Path("/Library/Application Support/QwenCode/settings.json")
    if sys.platform == "win32":
        return Path(r"C:\ProgramData\qwen-code\settings.json")
    return Path("/etc/qwen-code/settings.json")


def _system_defaults_path(cwd: str, system_settings: Path) -> Path:
    """Return Qwen's system-defaults path, including its environment override."""
    configured = os.environ.get("QWEN_CODE_SYSTEM_DEFAULTS_PATH")
    if configured:
        return _resolve_settings_path(configured, cwd)
    return system_settings.parent / "system-defaults.json"


def _workspace_settings_active(cwd: str) -> bool:
    """Match Qwen's rule that omits workspace settings in the home directory."""
    home = Path.home().resolve(strict=True)
    workspace = Path(cwd).resolve(strict=False)
    try:
        workspace = workspace.resolve(strict=True)
    except OSError:
        pass
    return workspace != home


def _settings_paths(cwd: str) -> list[Path]:
    """Return Qwen settings scopes in their documented merge order."""
    system_settings = _system_settings_path(cwd)
    paths = [
        _system_defaults_path(cwd, system_settings),
        _qwen_home(cwd) / "settings.json",
    ]
    if _workspace_settings_active(cwd):
        paths.append(Path(cwd) / ".qwen" / "settings.json")
    paths.append(system_settings)
    return paths


def _expand_env_vars(value: str) -> str:
    """Expand Qwen-style $VAR and ${VAR} references from the hook environment."""

    def replace(match: re.Match[str]) -> str:
        variable = match.group(1) or match.group(2)
        return os.environ.get(variable, match.group(0))

    return _ENV_VAR_PATTERN.sub(replace, value)


def _reject_json_constant(value: str) -> None:
    """Reject non-standard constants accepted by Python but not JSON.parse."""
    raise ValueError(f"invalid JSON constant: {value}")


def _read_disabled_skill_names(
    cwd: str,
    input_data: dict[str, Any],
    skill_name: str,
) -> frozenset[str] | None:
    """Read only Qwen's UNION-merged skills.disabled setting."""
    try:
        settings_paths = _settings_paths(cwd)
    except (OSError, RuntimeError, ValueError) as exc:
        _diagnostic(
            "skill_visibility_unknown",
            input_data,
            skill_name=skill_name,
            detail=f"settings_paths:{type(exc).__name__}",
        )
        return None

    disabled: set[str] = set()
    for settings_path in settings_paths:
        try:
            settings_mode = settings_path.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            _diagnostic(
                "skill_visibility_unknown",
                input_data,
                skill_name=skill_name,
                detail=f"{settings_path}:{type(exc).__name__}",
            )
            return None

        try:
            if not stat.S_ISREG(settings_mode):
                raise OSError("settings path is not a regular file")
            content = settings_path.read_text(encoding="utf-8")
            settings = json.loads(
                _strip_json_comments(content),
                parse_constant=_reject_json_constant,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            _diagnostic(
                "skill_visibility_unknown",
                input_data,
                skill_name=skill_name,
                detail=f"{settings_path}:{type(exc).__name__}",
            )
            return None

        if not isinstance(settings, dict):
            _diagnostic(
                "skill_visibility_unknown",
                input_data,
                skill_name=skill_name,
                detail=f"{settings_path}:invalid_root",
            )
            return None
        skills = settings.get("skills")
        if not isinstance(skills, dict):
            continue
        raw_names = skills.get("disabled")
        if not isinstance(raw_names, list):
            continue
        disabled.update(
            normalized
            for raw_name in raw_names
            if isinstance(raw_name, str)
            if (normalized := _expand_env_vars(raw_name).strip().lower())
        )
    return frozenset(disabled)


def _is_model_invocable(
    skill: _ResolvedSkill,
    skill_name: str,
    cwd: str,
    input_data: dict[str, Any],
) -> bool:
    """Return whether Qwen can dispatch the tool call to this disk Skill."""
    if skill.disable_model_invocation:
        _diagnostic("model_invocation_disabled", input_data, skill_name=skill_name)
        return False

    disabled_names = _read_disabled_skill_names(cwd, input_data, skill_name)
    if disabled_names is None:
        return False
    if skill_name.lower() in disabled_names:
        _diagnostic("skill_disabled_by_settings", input_data, skill_name=skill_name)
        return False
    return True


def _ensure_keys(input_data: dict[str, Any], skill_name: str) -> bool:
    """Ask the daemon to initialize missing trust without scanning Skills."""
    command = with_trace_context(
        ["agent-sec-cli", "skill-ledger", "init", "--no-baseline"],
        input_data,
    )
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=_INIT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _diagnostic(
            "key_init_failed",
            input_data,
            skill_name=skill_name,
            detail=type(exc).__name__,
        )
        return False
    if result.returncode != 0:
        _diagnostic(
            "key_init_failed",
            input_data,
            skill_name=skill_name,
            detail=f"exit_code={result.returncode}",
        )
        return False
    return True


def _show_skill(
    skill_dir: Path,
    input_data: dict[str, Any],
    skill_name: str,
) -> dict[str, Any] | None:
    """Return a validated Skill Ledger show response, or None on failure."""
    command = with_trace_context(
        ["agent-sec-cli", "skill-ledger", "show", str(skill_dir)],
        input_data,
    )
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=_CHECK_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _diagnostic(
            "show_failed",
            input_data,
            skill_name=skill_name,
            detail=type(exc).__name__,
        )
        return None
    if result.returncode != 0:
        _diagnostic(
            "show_failed",
            input_data,
            skill_name=skill_name,
            detail=f"exit_code={result.returncode}",
        )
        return None
    try:
        summary = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        _diagnostic("invalid_show_json", input_data, skill_name=skill_name)
        return None
    if not isinstance(summary, dict):
        _diagnostic("invalid_show_result", input_data, skill_name=skill_name)
        return None
    return summary


def _format_qwen(
    summary: dict[str, Any],
    skill_name: str,
    policy: str,
    input_data: dict[str, Any],
) -> str:
    """Map a managed Skill Ledger exposure message to Qwen HookOutput."""
    # ``skill-ledger show`` marks only unmanaged results explicitly. Managed
    # results omit the field, while accepting ``True`` keeps the hook compatible
    # with callers that already provide an explicit marker.
    if summary.get("status") == "error":
        _diagnostic("show_failed", input_data, skill_name=skill_name)
        return _noop()
    managed = summary.get("managed")
    if managed is False:
        _diagnostic("unmanaged", input_data, skill_name=skill_name)
        return _noop()
    if managed is not None and managed is not True:
        _diagnostic("invalid_managed", input_data, skill_name=skill_name)
        return _noop()

    status_value = summary.get("latestStatus")
    if not isinstance(status_value, str) or status_value not in _LEDGER_STATUSES:
        _diagnostic("unknown_status", input_data, skill_name=skill_name)
        return _noop()

    if "message" not in summary:
        _diagnostic(
            "missing_exposure_message",
            input_data,
            skill_name=skill_name,
            status=status_value,
        )
        return _noop()
    message = summary["message"]
    if message is None or (isinstance(message, str) and not message.strip()):
        return _noop()
    if not isinstance(message, str):
        _diagnostic(
            "invalid_exposure_message",
            input_data,
            skill_name=skill_name,
            status=status_value,
        )
        return _noop()

    reason = f"Skill Ledger [{status_value}] for '{skill_name}': {message.strip()}"
    if policy in {"debug", "observe"}:
        _diagnostic(
            "exposure_warning",
            input_data,
            skill_name=skill_name,
            status=status_value,
            detail=message.strip(),
        )
        return _noop()
    if policy == "warn":
        return _system_message(reason)
    if policy == "block":
        return _permission_decision("deny", reason)
    return _permission_decision("ask", reason)


def main() -> None:
    """Read one Qwen HookInput and emit one fail-open HookOutput."""
    if not _HOOK_ENABLED:
        print(_noop())
        return
    try:
        input_data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, ValueError):
        print(_noop())
        return
    if not isinstance(input_data, dict):
        print(_noop())
        return

    try:
        if input_data.get("hook_event_name") != "PreToolUse":
            print(_noop())
            return
        if input_data.get("tool_name") != _TOOL_NAME:
            print(_noop())
            return

        tool_input = input_data.get("tool_input")
        if not isinstance(tool_input, dict):
            _diagnostic("invalid_tool_input", input_data)
            print(_noop())
            return
        skill_name_value = tool_input.get("skill")
        if not isinstance(skill_name_value, str) or not skill_name_value.strip():
            _diagnostic("invalid_skill_name", input_data)
            print(_noop())
            return
        skill_name = skill_name_value.strip()

        cwd = input_data.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            _diagnostic("invalid_cwd", input_data, skill_name=skill_name)
            print(_noop())
            return

        skill = _resolve_skill_dir(skill_name, cwd, input_data)
        if skill is None:
            print(_noop())
            return
        if not _is_model_invocable(skill, skill_name, cwd, input_data):
            print(_noop())
            return

        policy = _read_policy(input_data)
        if not _ensure_keys(input_data, skill_name):
            print(_noop())
            return
        summary = _show_skill(skill.directory, input_data, skill_name)
        if summary is None:
            print(_noop())
            return
        print(_format_qwen(summary, skill_name, policy, input_data))
    except Exception as exc:
        _diagnostic(
            "unexpected_error",
            input_data,
            detail=type(exc).__name__,
        )
        print(_noop())


if __name__ == "__main__":
    main()
